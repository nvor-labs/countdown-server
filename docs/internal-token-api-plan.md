# Claude Code Execution Plan: Internal Token API & SQLite WAL Mode

> **Goal:** Make `countdown-server` the **sole container touching `broker.db`** so SQLite can safely run in **WAL mode**, eliminate multi-container DB locking, keep all master secrets (`CREDENTIAL_ENCRYPTION_KEY`, Spotify `refresh_token`, NRK `Cookie` headers, Apple Music `.p8` key) strictly inside the broker, and set up zero-overlap migration of the 6 broker providers into `countdown`.

---

## 1. Parallel Execution Model (Waves & Claude Code Worker Concurrency)

To run multiple Claude Code workers in tandem **without merge conflicts or broken intermediate states**, follow two strict rules:

1. **One `git worktree` + one feature branch per Claude worker** (e.g., `git worktree add ../cs-glow -b feature/internal-glow`).
2. **Strict file ownership per wave:** Shared "hub" files (`docker-compose.yml`, `broker/__init__.py`, `broker/config.py`, `broker/db.py`, `broker/providers/loop.py`, `secrets-map.json`, `tests/test_compose.py`, `tests/test_caddyfile.py`) are **only ever edited in single-worker waves** (Waves 0 & 3). Parallel workers (Waves 1 & 2) only touch isolated provider/handler/test files.

```mermaid
flowchart TB
    W0["Wave 0 (1 Claude worker — Sequential)<br/>Prod bugfixes + /internal/* skeleton, auth, Caddy 404,<br/>OpenBao secret, shared InternalClient helper"]
    subgraph W1["Wave 1 (Up to 4 concurrent Claude workers — Zero File Overlap)"]
        W1A["Worker A: bikes_map"]
        W1B["Worker B: developer"]
        W1C["Worker C: parcel"]
        W1D["Worker D: glow"]
    end
    subgraph W2["Wave 2 (2 concurrent Claude workers — Zero File Overlap)"]
        W2A["Worker A: nrk (token renew + unlink)"]
        W2B["Worker B: music (Spotify + Apple Music + plays)"]
    end
    W3["Wave 3 (1 Claude worker — Sequential Cutover)<br/>Drop all provider DB mounts, strip Flask from loop.py,<br/>enable SQLite WAL + busy_timeout, update dev db-viewer"]
    DEV["Deploy to Dev -> Verify WAL + all 6 providers -> Promote to Prod"]
    subgraph W4["Wave 4 (Optional Follow-Up: Move Providers to countdown)"]
        W4A["1 worker: countdown-api schemas + owner_repo check"]
        W4B["Up to 3 workers in countdown: port providers onto ProviderRunner"]
        W4C["1 cutover PR: remove retired twins from countdown-server"]
        W4A --> W4B --> W4C
    end

    W0 --> W1
    W1 --> W2
    W2 --> W3
    W3 --> DEV
    DEV --> W4
```

### Worker Count & Conflict Summary

| Wave | Concurrent Claude Workers | Scope | Parallel? | Why |
| --- | :---: | --- | :---: | --- |
| **Wave 0** | **1** | Foundation + urgent prod fixes | No (blocker) | Touches hub files (`broker/__init__.py`, `config.py`, `docker-compose.yml`, `secrets-map.json`, `test_caddyfile.py`). |
| **Wave 1** | **Up to 4** (`bikes_map`, `developer`, `parcel`, `glow`) | 4 independent read-only providers | **Yes — 100% disjoint files** | Wave 0 pre-registers the route modules & client helper; each worker owns only its provider + endpoint implementation + unit tests. |
| **Wave 2** | **2** (`nrk`, `music`) | 2 write-back token providers | **Yes — 100% disjoint files** | `nrk` touches only `nrk_session.py` + `providers/nrk.py`; `music` touches only `spotify.py` + `apple_music.py` + `providers/music.py`. (Can overlap with Wave 1 for up to 6 workers, though 3–4 is optimal for PR review bandwidth.) |
| **Wave 3** | **1** | Compose cutover + WAL flip | No (single cutover) | Edits `docker-compose.yml`, `broker/db.py`, `loop.py`, `test_db.py`, `test_compose.py`, and `db-viewer`. |
| **Wave 4** | **1 → 3 → 1** | Move providers to `countdown` | Parallel inside `countdown` | Contract PR first, then 3 parallel provider ports in `countdown`, then 1 cleanup PR in `countdown-server`. |

---

## 2. Phase-by-Phase Technical Specification

### Wave 0 — Foundation & Urgent Hardening (**1 Claude Worker**, 2 small PRs)

> **Done (2026-12-15).** It landed as six PRs: #764 (Spotify callback XSS), #765 (`busy_timeout` and the read-only engine's pragma hook), #766 (`pending_pairings` cascade, migration 0057), #767 (Caddy `caddy.env` and the session cookie settings), #768 (a per-device lock on config saves) and #769 (the internal API skeleton). `gunicorn.conf.py` keeps `threads = 32`, because nothing showed a bump was needed. Where the text below differs from what merged, the code is right. The corrections are noted inline.

#### PR 0A: Urgent Production Fixes (Pre-Requisite)
Fix high-priority issues before changing DB/provider plumbing:

- **`docker-compose.yml` (lines 529–559):** Add `env_file: [caddy.env]` to the `caddy` service so `{env.LOGS_INGEST_TOKEN}` is populated in prod; add an assertion in `tests/test_caddyfile.py`.
- **`broker/routes/spotify_oauth.py` (lines 29–31):** Escape `error` with `markupsafe.escape(error)` (or return `Response(..., mimetype="text/plain")`) to close reflected XSS on `APP_HOST`.
- **`broker/config.py` (lines 12–19):** Read `SESSION_COOKIE_SECURE` (`os.environ.get("SESSION_COOKIE_SECURE", "").lower() == "true"`) and `SESSION_COOKIE_SAMESITE` (`os.environ.get("SESSION_COOKIE_SAMESITE") or "Lax"`).
- **`broker/models.py` (line 142) + Alembic migration:** Add `ondelete="CASCADE"` to `PendingPairing.device_id` and add `pending_pairings` cascade relationship on `Device` so `_drop_stale_screens()` and `forget()` never crash with `IntegrityError`. Add regression test in `tests/services/test_registration.py` (*correction:* that file doesn't exist; the tests are in `tests/routes/test_registration.py`).
- **`broker/db.py` (lines 64–65):** Add `dbapi_conn.execute("PRAGMA busy_timeout = 5000")` inside `_enable_foreign_keys` (rename to `_configure_sqlite`).
  *Correction:* Python's `sqlite3.connect` already defaults to `timeout=5.0`, which is `busy_timeout = 5000`, so this only made the existing value explicit. The read-only engine, by contrast, had no connect hook at all and wasn't enforcing foreign keys. Under the rollback journal, a transaction that read first and then tries to write gets `SQLITE_BUSY` at once when another connection holds the write lock, because SQLite skips the busy handler to avoid a deadlock. Only WAL (Wave 3) or `BEGIN IMMEDIATE` fixes that.
- **`broker/routes/devices.py` (lines 448–459):** Protect `_locked_config()` / `PUT /api/devices/config*` against 32-thread `gthread` races (per-`device_id` `threading.Lock` or `BEGIN IMMEDIATE` on config save transactions).
- **`gunicorn.conf.py` (line 17):** Consider bumping `threads = 64` for extra headroom alongside touchscreen SSE feeds and `/internal/*` calls.

#### PR 0B: Internal API Skeleton, Auth, Caddy Guard & Shared Client
> **Manual prerequisite (outside repo):** Add a random 32-byte hex secret at `countdown/dev/internal#api_token` and `countdown/prod/internal#api_token` in OpenBao, and update `cloud-stack`'s `openbao/roles.json` so `countdown-server-{dev,prod}` (and later `countdown-{dev,prod}`) can read it.

Files this single worker creates/edits:
1. **`secrets-map.json`:** Add `internal.env` mapping `INTERNAL_API_TOKEN` for both `dev` and `prod` (mount `internal.env` on `countdown-server` and on all 6 provider services in `docker-compose.yml`, plus set `BROKER_INTERNAL_URL: http://countdown-server:5000` on the 6 providers).
2. **`broker/config.py`:** Load `app.config["INTERNAL_API_TOKEN"] = os.environ.get("INTERNAL_API_TOKEN", "")`.
3. **`broker/internal_auth.py` (new):**
   - Decorator `@require_internal_auth`:
     - Reads `current_app.config["INTERNAL_API_TOKEN"]`; if empty/unset, fail closed with `503`.
     - Extracts `Authorization: Bearer <token>`, verifies with `hmac.compare_digest`. Returns `401` on mismatch.
     - Sets `Cache-Control: no-store` on all responses via blueprint `after_request`.
       *Correction:* a blueprint's `after_request` doesn't run for a path under `/internal` that matches no route. An app-wide hook (`internal_auth.no_store`) checks the path prefix instead.
     - Never reads or trusts `Remote-*` / `X-Authentik-*` headers.
4. **`broker/routes/internal/` (new package — pre-register modular blueprints so Wave 1/2 workers NEVER collide):**
   - `broker/routes/internal/__init__.py` registers 6 sub-blueprints under `/internal/providers`:
     - `bikes_map.py`, `developer.py`, `parcel.py`, `glow.py`, `nrk.py`, `music.py` (initially empty stub blueprints).
   - Register the parent blueprint in `broker/__init__.py` (outside `/api/*` so `tests/test_api_contract.py` stays green, and outside `broker/cors.py` so browsers receive zero CORS headers).
5. **`docker-compose.yml` + `tests/test_caddyfile.py`:**
   - Add an explicit Caddy block on `APP_HOST` that answers 404 for `/internal`. As merged:
     ```yaml
     caddy_0.@internal.path: /internal /internal/*
     caddy_0.handle_3: "@internal"
     caddy_0.handle_3.respond: "404"
     caddy_0.handle_4.import: countdown_auth
     caddy_0.handle_4.reverse_proxy: "{{upstreams 5000}}"
     ```
     *Corrections:* caddy-docker-proxy only reads numeric `_N` suffixes as ordering, so a `handle_internal` label would become an unknown directive and break the whole Caddyfile. The label number doesn't set the order either: Caddy sorts a `handle` with no matcher (the catch-all) after every `handle` that has one. `/internal/*` alone misses a bare `/internal`.
   - Add tests in `tests/test_caddyfile.py` proving `/internal/providers/developer/targets` returns `404` on `APP_HOST`, `API_HOST`, and `LEGACY_HOST`.
     *Correction:* LEGACY_HOST redirects anything that isn't the screens' API to APP_HOST, which then answers 404. API_HOST already answered 404.
   - **Keep `broker_data` mounts and `loop.py` working** during Waves 1–2 so every provider migrates incrementally without breaking the others.
6. **`broker/providers/internal_client.py` (new):**
   - Thin, typed `requests.Session` wrapper used by all 6 migrated providers:
     - Reads `BROKER_INTERNAL_URL` (default `http://countdown-server:5000`) and `INTERNAL_API_TOKEN`.
     - Sends `Authorization: Bearer <token>`, sets explicit `(connect=3, read=10)` timeouts, bounded retries on `502/503/504/ConnectionError` for idempotent GETs only, and privacy-safe error logging (never logs URLs with IDs/tokens or response bodies).
   - Add optional `client: InternalClient | None = None` support to `ProviderLoop.__init__` (auto-constructed from env when unset).
   - Add unit tests in `tests/providers/test_internal_client.py`.

---

### Wave 1 — Migrate the 4 Read-Only Providers (**Up to 4 Concurrent Claude Workers**)

Launch up to 4 worktrees off `main` (after PR 0B merges).

> **Done (2026-12-15).** #771 (developer), #772 (bikes map), #773 (parcel) and #774 (glow), with the endpoints as below. Where it differs, the code is right. The providers dropped their own `broker.db` and `broker.models` imports, but they still loaded the database: `broker/__init__.py` imported the whole app, so any `import broker.<anything>` loaded it too. Wave 3 fixed that.

> **Strict rule for Waves 1 & 2:** Do **NOT** edit `docker-compose.yml`, `broker/__init__.py`, `broker/config.py`, `broker/db.py`, `broker/providers/loop.py`, `secrets-map.json`, or `tests/test_compose.py`.

#### Worker 1A: `bikes_map`
- **Owned files:** `broker/routes/internal/bikes_map.py`, `broker/providers/bikes_map.py`, `tests/routes/test_internal_bikes_map.py`, `tests/providers/test_bikes_map_provider.py`
- **Endpoint:** `GET /internal/providers/bikes-map/positions` → `{"positions": sorted(bike_share.members())}`
- **Provider change:** Replace `with self.app.app_context(): bike_share.members()` with `self.client.get_json("/internal/providers/bikes-map/positions")["positions"]`. Remove `broker.db` and `broker.services.bike_share` imports from `bikes_map.py`. Keep `self.root` (`/srv/bikes-map`) untouched.
- **Safety invariant:** If the internal API returns 5xx or times out, **abort the cycle and do NOT call `bikes_map.sweep()`** so a transient broker restart never deletes `.pmtiles` maps.

#### Worker 1B: `developer`
- **Owned files:** `broker/routes/internal/developer.py`, `broker/providers/developer.py`, `tests/routes/test_internal_developer.py`, `tests/providers/test_developer_provider.py`
- **Endpoint:** `GET /internal/providers/developer/targets` → `{"targets": [{"device_id": ..., "github_token": ... | null}]}` (reusing the query in `developer.py:75-87`, logging and skipping/nulling on `InvalidToken`).
- **Provider change:** Replace `wanted_devices()` DB query with `InternalClient.get_json(...)`. Remove `broker.db` and `broker.models` imports.

#### Worker 1C: `parcel`
- **Owned files:** `broker/routes/internal/parcel.py`, `broker/providers/parcel.py`, `tests/routes/test_internal_parcel.py`, `tests/providers/test_parcel_provider.py`
- **Endpoint:** `GET /internal/providers/parcel/targets` → `{"targets": [{"device_id": ..., "api_key": ..., "timezone": ..., "kept_hours": ..., "days_ahead": ...}]}` (for paired devices with `parcels_enabled` and a valid decrypted `ParcelKey`, preserving `InvalidToken` handling).
- **Provider change:** Replace `DeviceConfig` + `get_parcel_api_key` SQLite reads with the internal API response. Remove `broker.db`, `broker.models`, and `broker.services.parcel_key` imports.

#### Worker 1D: `glow`
- **Owned files:** `broker/routes/internal/glow.py`, `broker/providers/glow.py`, `tests/routes/test_internal_glow.py`, `tests/providers/test_glow.py`
- **Endpoint:** `GET /internal/providers/glow/targets` → `{"targets": [{"device_id": ..., "username": ..., "password": ..., "timezone": ...}]}`.
- **Provider change:** Replace `accounts()` SQLite query with `InternalClient.get_json(...)`. Remove `broker.db` and `broker.models` imports.

---

### Wave 2 — Migrate the 2 Stateful Write-Back Providers (**2 Concurrent Claude Workers**)

> **Done (2026-12-15).** #776 (nrk), and music as two stacked PRs: #775 (the broker's routes and the Spotify refresh lock) and #777 (the provider). The endpoints are as below. Where it differs, the code is right. Neither provider's `main()` dropped `create_app` as planned: `tests/test_compose.py` allowed the writable data mount only to a provider that started `create_app`, and that test belonged to Wave 3, so both kept it until then. The pure Spotify and Apple Music HTTP calls stayed in `broker/clients/spotify.py` and `apple_music.py`, beside the broker's token code, which imports the database. Wave 3 split them out. Since #777, a broker with no MusicKit key shows empty Apple Music top lists, rather than counting them from an older log.

#### Worker 2A: `nrk`
- **Owned files:** `broker/routes/internal/nrk.py`, `broker/providers/nrk.py`, `broker/services/nrk_session.py` (add per-`user_id` refresh lock if needed), `tests/routes/test_internal_nrk.py`, `tests/providers/test_nrk_provider.py`
- **Endpoints (delegating to `broker/services/nrk_session.py`):**
  1. `GET /internal/providers/nrk/targets` → `{"targets": [{"device_id": ..., "owner_id": ..., "pinned": [...]}]}`
  2. `POST /internal/providers/nrk/owners/<owner_id>/token` (JSON `{"renew": false}`) → calls `nrk_session.access(owner_id, renew=renew)` inside broker:
     - `200 {"access_token": ..., "nrk_user_id": ...}`
     - `404 {"error": "not_linked"}` on `NotLinkedError` (broker unlinks dead session & clears Redis keys)
     - `502` on transient `nrk.NrkError`
- **Provider change:** Fetch targets & short-lived access token per `owner_id` via `InternalClient`; on `SessionRefusedError` (401), call `/token` once with `{"renew": true}` and retry. **NRK `Cookie` header never leaves `countdown-server`.** Remove `create_app`, `broker.db`, `broker.models`, and `broker.services.nrk_session` from `broker/providers/nrk.py`.

#### Worker 2B: `music` (Spotify + Apple Music)
- **Owned files:** `broker/routes/internal/music.py`, `broker/providers/music.py`, `broker/clients/spotify.py`, `broker/clients/apple_music.py`, `tests/routes/test_internal_music.py`, `tests/providers/test_music_provider.py`
- **Endpoints:**
  1. `GET /internal/providers/music/targets` → `{"targets": [{"device_id": ..., "services": ["spotify", "apple_music"]}]}`
  2. `POST /internal/providers/music/devices/<device_id>/spotify-token` (`{"force_refresh": false}`) → broker refreshes `SpotifyToken` under a per-`owner_id` `threading.Lock` (preventing concurrent refresh races with touchscreen `GET /api/devices/spotify/token`) and returns `200 {"access_token": ...}` or `404`.
  3. `POST /internal/providers/music/devices/<device_id>/apple-music-token` → returns `200 {"developer_token": ..., "user_token": ...}` or `404`; `DELETE` on the same path clears an invalid user token on 401/403.
  4. `POST /internal/providers/music/devices/<device_id>/apple-music-plays` → persists newly observed plays to `apple_music_plays` (`seen_ids` cursor) inside SQLite and returns `200 {"top": {...}}`.
- **Provider change:** Extract pure HTTP functions taking `access_token: str` in `broker/clients/spotify.py` so `music.py` never reads `SpotifyToken` rows. **Spotify `refresh_token` and Apple Music `.p8` key never leave `countdown-server`.** Remove `create_app`, `broker.db`, and `broker.models` from `broker/providers/music.py`.

---

### Wave 3 — Cutover: Drop DB Mounts, Strip Flask from Providers & Enable SQLite WAL (**1 Claude Worker**)

Start Wave 3 only after **all** Wave 1 + Wave 2 PRs are merged to `main`.

> **Done (2026-12-15)**, as a stack of two PRs. Where the text below differs, the code is right. The verification gate below still has to be done on dev.
> - **#778** takes the providers off the database. `loop.py` loses `read_only_app()`, and `db.init_read_only_app()` goes. `broker/__init__.py` stops importing the app: `create_app` is now in `broker/app.py`, and `from broker import create_app` imports it lazily. The Web API calls move to `clients/spotify_api.py` and `clients/apple_music_api.py`. `bike_share.members()` moves to `bike_share_members.py`. Dead code goes: `services/music.apple_music_queue`/`apple_music_top` and `apple_music.recent_tracks`.
> - **#778, compose:** the providers lose `broker_data`, `broker.env` and `settings.env` (none read anything from them). They gain `depends_on` on the broker and on Redis, both `service_healthy`. A `countdown_internal` network with a fixed name joins the broker and Redis; Redis stays on `default` as well. `tests/providers/test_no_database.py` imports each provider in a fresh interpreter and checks that no database module loads.
> - **#779** (stacked on #778) turns on WAL and fixes the db-viewer:
>   - *WAL:* the pragmas as below.
>   - *Backups:* `_back_up` copies with `db.copy_to`, which switches the copy out of WAL mode, so `broker.db.bak-*` is one file that can be restored on its own. A backup of a WAL database is itself in WAL mode, which the plan didn't foresee.
>   - *db-viewer:* Option A. The broker itself writes the copy every minute (`services/db_viewer.py`, started in `gunicorn.conf.py` where `DB_VIEWER=true`) into a new `db_viewer_snapshot` volume, which the viewer mounts `:ro`. A copy loop inside the viewer would have had to read the live WAL file on a read-only mount, which is the very problem being fixed.
>   - *Docs:* `docs/database.md` says how to go back to the rollback journal, and that a restore must delete `broker.db-wal` and `broker.db-shm` first. The image has no `sqlite3` CLI, so the commands use Python.

1. **Simplify `broker/providers/loop.py`:**
   - Delete `read_only_app()` and remove all `Flask` / `broker.db` imports.
   - `ProviderLoop` takes `(store: redis.Redis, client: InternalClient, clock=...)` — zero SQLAlchemy, zero Flask app context, zero migrations, zero `CREDENTIAL_ENCRYPTION_KEY` in any provider container.
2. **Update `docker-compose.yml`:**
   - Remove `broker_data` volumes, `broker.env`, and `settings.env` from **all 6 provider containers** (`spotify-provider`, `nrk-provider`, `developer-provider`, `parcel-provider`, `bikes-map-provider`, `glow-provider`).
   - Give all 6 provider containers only `redis.env` + `internal.env` + `BROKER_INTERNAL_URL=http://countdown-server:5000` + `depends_on: countdown-server: condition: service_healthy`.
   - Add a named `countdown_internal` Docker network (attached to `countdown-server` and `redis`) ready for Wave 4.
   - **Dev `db-viewer` (`sqlite-web`) WAL fix:** Because `sqlite-web` runs as UID `10001` (`sqlite-web/Dockerfile`) and WAL readers must write to `broker.db-shm`, choose one of:
     - *(Option A — keeps `:ro` mount)* Have `db-viewer` read a fresh backup snapshot of `broker.db` (or run a tiny backup copy on startup/interval in dev).
     - *(Option B)* Run `countdown-server` as non-root sharing a GID with `sqlite-web`, mount `broker_data:/app/data` (rw for `-shm`), and keep `sqlite_web --read-only` enforcing read-only queries at the app layer.
     - Update `tests/test_compose.py:112-119` to match.
3. **Flip SQLite to WAL mode in `broker/db.py`:**
   - Delete `init_read_only_app()`.
   - In `_configure_sqlite` (`connect` event):
     ```python
     dbapi_conn.execute("PRAGMA foreign_keys = ON")
     dbapi_conn.execute("PRAGMA busy_timeout = 5000")
     dbapi_conn.execute("PRAGMA journal_mode = WAL")
     dbapi_conn.execute("PRAGMA synchronous = NORMAL")
     ```
   - Update `tests/test_db.py:351-358` to assert `journal_mode == "wal"`, `busy_timeout == 5000`, and `foreign_keys == 1`.
   - Update `tests/test_compose.py`: replace `_broker_apps()` / `_read_only_apps()` DB mount tests with a **strict negative invariant** asserting **zero** provider containers mount `broker_data` or `broker.env`.
4. **Update `docs/architecture.md` & `docs/database.md`** to document WAL mode and single-owner SQLite.

#### Verification Gate (Before Wave 4)
Deploy Wave 3 to **dev**, then verify:
- `sqlite3 /opt/countdown-server/data/broker.db "PRAGMA journal_mode;"` outputs `wal` and `-wal` / `-shm` files exist.
- `docker inspect` confirms **only `countdown-server`** (and dev `db-viewer` if Option B) mounts `broker_data`.
- All 6 providers log clean cycles in VictoriaLogs with zero `401`/`500`/`database is locked` errors.
- `curl -i https://app.countdown.build/internal/providers/developer/targets` returns **404**.
- Promote to **prod**.

---

### Wave 4 (Follow-Up) — Move the 6 Providers into `countdown`

> **In progress.** Networking ruling (2026-12-15), in #780:
> - **Why the plan's network doesn't work:** countdown's containers run with `network_mode: host`, which is how they reach Redis at `127.0.0.1:6379`. A container on the host's network can't join a Docker network, so `external: countdown_internal` (Worker A below) can't work, and the broker's name, `countdown-server`, doesn't resolve from those containers.
> - **What replaces it:** gunicorn binds a second port, `0.0.0.0:5001`, beside `5000`, and compose publishes it as `127.0.0.1:5001:5001`, on the host's loopback only. Countdown's providers set `BROKER_INTERNAL_URL=http://127.0.0.1:5001`, with the same `INTERNAL_API_TOKEN`.
> - **What the port serves:** only `/internal/*`. A request there bypasses Caddy, which strips and sets the login's `Remote-*` headers, so the broker answers 404 for any other path (`OnlyInternalOnItsPort`, `broker/internal_auth.py`, outermost in the WSGI stack). It reads the port from gunicorn's `SERVER_PORT`, which is the accepting socket's port; the `Host` header can't change it, and `ProxyFix` trusts no `X-Forwarded-Port`.
> - **What stays:** port `5000` isn't published and still serves `/internal` for the broker's own providers (bikes map stays in countdown-server). The healthcheck stays on `5000`. The `countdown_internal` network is left in place, unused, for a later cleanup.
>
> Progress (2026-12-15):
> - **countdown's ports, all merged.** nvorkinn/countdown#469 adds the internal API's client to countdown's providers. The ports are countdown #470 (glow), #472 (nrk), #473 (developer and parcel) and #474 (music). Countdown #476 adds their console scripts and compose services in the `broker-providers` profile, which no deploy turns on. Each runs on `ProviderRunner`, on the host's network, and calls `BROKER_INTERNAL_URL=http://127.0.0.1:5001`.
> - **countdown-server #782:** puts a screen with only Apple Music on into `v1:sub:spotify`. countdown's music port fetches only the targets in that set, and countdown-server's own copy didn't need them there. Released in **v3.139.0**, which has to be on prod before the cutover (promoted on 2026-12-15).
> - **The cutover, countdown-server's half** (`refactor/remove-moved-providers`): compose drops `spotify-provider`, `nrk-provider`, `developer-provider`, `parcel-provider` and `glow-provider`, and the `countdown_internal` network. The deploy's `docker compose up --remove-orphans` (`scripts/deploy-context.sh`) stops and removes their containers. The five modules and their tests go, with the code only they used:
>   - `clients/glowmarkt.py`, `clients/parcel.py` and `clients/spotify_api.py`;
>   - `services/developer.py`, `clients/github.py`, `clients/workflow_graph.py` and `clients/ai_plans.py`;
>   - `services/music.py` and `album_art.py`;
>   - `apple_music_api.recently_played`;
>   - the `tzdata` dependency.
>
>   The `/internal/providers/*` routes, `require_internal_auth` and the loopback listener all stay: countdown's ports call them. So do `providers/loop.py` and `providers/internal_client.py`, which the bikes map provider runs on. It ships in the same window as countdown's PR that takes the five out of their profile (nvorkinn/countdown#477), and countdown's release goes first. Until this one is promoted, both write the same keys, with the same values from the same broker. The deploy recreates Redis (its networks change), so the subscriptions are published again after it (`flask config publish`).
> - **Not done:** step 1 below, the `owner_repo` field in countdown-api's `store.yaml`.
> - **Apple Music removed after Wave 4.** Countdown shows Spotify only. countdown-api #197 took Apple Music out of the contract, countdown's bump PR (#480) took it out of the renderer and the music provider, and countdown-server's bump PR (#787) removed the three Apple Music routes, the `apple_music` config section, the link flow, the MusicKit settings and the tables (migration 0058). Nothing on prod used it. `/internal/providers/music/targets` now answers each screen with `"services": ["spotify"]`. #782's Apple-only subscription went with it. The Apple Music parts of this plan are history.

1. **1 Claude worker in `countdown-api`:** Promote `/internal/providers/*` schemas into `store.yaml` + add an `owner_repo` field to every Redis data key so CI enforces single-writer ownership across both repos.
2. **Up to 3 concurrent Claude workers in `countdown`:**
   - **Worker A:** Port `developer` + `parcel` onto `ProviderRunner` (joining `external: countdown_internal` network).
   - **Worker B:** Port `glow` onto `ProviderRunner`.
   - **Worker C:** Port `nrk` + `music` onto `ProviderRunner`.
   - *(Optional: leave `bikes_map` in `countdown-server` since it holds no user tokens and writes directly into the `countdown_bikes_map` volume the broker serves.)*
3. **1 cutover PR in `countdown-server`:** Remove each retired provider from `countdown-server/docker-compose.yml` in the same release window as `countdown` enables it, verified by the new `owner_repo` CI test.

---

## 3. Safeguards Against Race Conditions & Breaking Changes

| Risk | Safeguard |
| --- | --- |
| **Parallel Claude workers causing merge conflicts** | Hub files (`docker-compose.yml`, `__init__.py`, `config.py`, `db.py`, `loop.py`, `test_compose.py`) are locked to single-worker waves (0 & 3). Wave 0 pre-wires modular `broker/routes/internal/<provider>.py` files so Waves 1 & 2 have **zero overlapping file paths**. |
| **Concurrent Spotify / NRK token refresh race** | Per-`owner_id` `threading.Lock` inside the single Gunicorn process guards Spotify and NRK refreshes so touchscreen polls and providers never race to rotate the same token. |
| **Caddy exposing `/internal/*` on `APP_HOST`** | Explicit `@internal` → `respond 404` above `handle_3`, asserted in `tests/test_caddyfile.py`, PLUS mandatory `Authorization: Bearer <INTERNAL_API_TOKEN>` (fail-closed `503` if unset) and excluded from `broker/cors.py`. |
| **Transient broker restart wiping `bikes_map` `.pmtiles`** | `bikes_map` aborts its cycle (skips `bikes_map.sweep()`) on any non-200 or network error from `/internal/providers/bikes-map/positions`. |
| **Rolling deploy / rollback safety** | Waves 1 & 2 are backward-compatible (`depends_on: countdown-server: condition: service_healthy`). If Wave 3 ever needs a rollback to rollback-journal mode, checkpoint WAL cleanly (`sqlite3 broker.db "PRAGMA journal_mode=DELETE;"`). *Corrections:* no provider had that `depends_on` until Wave 3 (glow had one on Redis only). The image has no `sqlite3` CLI, the broker has to be stopped first, and a restored copy needs `broker.db-wal` and `broker.db-shm` deleted beside it. `docs/database.md` ("Going back to the rollback journal") has the commands. |

---

## 4. Copy-Paste Claude Code Worker Prompts

### Setup worktrees (example for Wave 1)
```bash
cd /Users/nikolai/IdeaProjects/countdown-server
git checkout main && git pull
git worktree add ../cs-bikes-map -b feature/internal-bikes-map
git worktree add ../cs-developer -b feature/internal-developer
git worktree add ../cs-parcel    -b feature/internal-parcel
git worktree add ../cs-glow      -b feature/internal-glow
```

### Worker Prompt Template (Wave 1 & Wave 2)
```markdown
You are Worker [1B: developer] executing Wave [1] of `docs/internal-token-api-plan.md` in `countdown-server`.

## Scope & Strict File Ownership
You may ONLY create or modify these files:
- `broker/routes/internal/developer.py`
- `broker/providers/developer.py`
- `tests/routes/test_internal_developer.py`
- `tests/providers/test_developer_provider.py`

DO NOT edit `docker-compose.yml`, `broker/__init__.py`, `broker/config.py`, `broker/db.py`, `broker/providers/loop.py`, `secrets-map.json`, or `tests/test_compose.py`. Another wave owns those files.

## Requirements
1. Follow the specification for your worker in `docs/internal-token-api-plan.md`.
2. Guard every new route with `@require_internal_auth` and ensure `Cache-Control: no-store`.
3. Reuse existing decryption/error handling (`InvalidToken` logged without leaking secrets, postcodes, coordinates, or raw tokens).
4. Remove direct SQLite (`broker.db` / `broker.models`) imports from your provider module and fetch via `InternalClient`.
5. Add unit tests covering: auth required (401/503), happy path, invalid/missing credentials, and provider resilience when the internal API returns 502 or times out.
6. Run targeted checks only (do not run the full sharded suite):
   - `uv run python -m pytest tests/routes/test_internal_developer.py tests/providers/test_developer_provider.py`
   - `uv run ruff check` and `uv run ty check` on your modified files.
```

### Worker Prompt Template (Wave 0 & Wave 3)
```markdown
You are the single sequential worker executing Wave [0 / 3] of `docs/internal-token-api-plan.md` in `countdown-server`.

Follow every item listed under Wave [0 / 3] in `docs/internal-token-api-plan.md`, keeping all existing invariants (`test_caddyfile.py`, `test_compose.py`, `test_db.py`, `test_api_contract.py`) updated and passing. Run targeted pytest modules plus `uv run ruff check` and `uv run ty check` on all changed files before opening the PR.
```
