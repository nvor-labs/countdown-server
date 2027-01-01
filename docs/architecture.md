# How the pieces fit together

Who calls whom, which secret is which, and what happens when. The [README](../README.md) says how to run and deploy
it; [the database](database.md) has the tables.

## The parts

| Part | Where | What it does |
|---|---|---|
| **Screen** | [countdown-esp32](https://github.com/nvor-labs/countdown-esp32) | An ESP32 driving a 7.5" 800x480 black-and-white e-paper panel. Registers with the broker, then polls it for finished frames. It draws nothing itself. |
| **Render pool** | [countdown](https://github.com/nvor-labs/countdown), on the same host | Workers and a ticker. Draws every screen in `v1:render:screens` from its config and panel data in Redis, and writes the frame back to Redis. It never calls the broker. |
| **countdown's providers** | countdown, on the same host | Fetch TfL, Entur, weather and notice data for the stops and places in the broker's subscriptions, into Redis. And glow (energy), music (Spotify), developer (GitHub), parcel (Parcel) and nrk (NRK podcasts), which need credentials only the broker holds: they ask the broker for them over its internal API (`/internal/providers/*`, `broker/routes/internal`). They moved there from this repository. |
| **countdown-server** (the broker) | this repository | Device identities, pairing, settings, linked accounts, the configs and subscriptions in Redis, and serving frames. State is one SQLite file, in WAL mode, which only the broker opens ([the database](database.md#one-owner-in-wal-mode)). |
| **The bikes map provider** | this repository, the broker's image | The Bikes tab's maps, cut from Protomaps' planet build into a volume the broker serves, so it runs here. It asks the broker for the positions over its internal API (`/internal/providers/*`, `broker/routes/internal`): it has no database, no key and none of the broker's other secrets. After each cycle it tells Mosquitto how it is, as countdown's providers do. |
| **The reverse proxy** | [cluster](https://github.com/nvor-labs/cluster): each environment's Traefik | TLS and routing, and the sign-in gate for browser pages. The routes are there, in `countdown/ingress.yaml`. |
| **Tinyauth** | cluster | Answers the reverse proxy's forward auth: checks the visitor's Pocket ID login and group against each app's rule, and passes the user on in `Remote-*` headers. |
| **Pocket ID** | cluster | The passkey-only identity provider, at `id.<domain>`. Users sign in here, with accounts an admin makes beforehand; the broker reads their groups through its API. |
| **Redis** | cluster (upstream's image) | The store between the broker, the providers and the render pool. A cache: nothing on disk. |
| **Mosquitto** | cluster (upstream's image) | The MQTT broker that keeps each touchscreen's latest state, which countdown-server publishes, and each provider's, which it publishes itself, for Devi. |
| **Devi** | [devi](https://github.com/nvor-labs/devi), on dev's host | Shows the touchscreens live, from Mosquitto, which it reaches at the host's Tailscale address as a user of its own. |
| **VictoriaLogs, VictoriaMetrics** | cluster (upstream's images) | Logs and metrics from the containers, the render pool and the screens. |
| **Fluent Bit** | [cluster](https://github.com/nvor-labs/cluster) | Collects the containers' logs and the host's metrics, and relays the render pool's metrics, to the two above. |
| **countdown-api** | [countdown-api](https://github.com/nvor-labs/countdown-api), the `vendor/countdown-api` submodule | The store contract: every Redis key shared with countdown, the models of their values, and the fixtures both sides test against. |

## Who talks to whom

Arrows point the way the data goes. The blue path is a frame on its way to the screen: the render pool writes it to
Redis, the broker reads it from there, and serves it through the reverse proxy to the ESP32 when the screen polls.

```mermaid
flowchart TB
    PH["Phone / browser"]
    ESP["ESP32 screen"]
    CD["Reverse proxy"]
    TA["Tinyauth"]
    PI["Pocket ID"]
    subgraph broker["countdown-server"]
        BR["Flask app"]
        DB[("SQLite")]
        BP["Bikes map provider"]
    end
    RD[("Redis")]
    subgraph pid["countdown"]
        PP["Providers: TfL, Entur, weather, notices,<br/>glow, music, developer, parcel, nrk"]
        RP["Render pool"]
    end
    API["Third-party APIs"]
    MQ["Mosquitto"]
    DV["Devi"]

    PH -- "settings" --> CD
    CD -. "forward auth" .-> TA
    TA -. "login" .-> PI
    ESP -- "poll" --> CD
    CD -- "frame" --> ESP
    CD -- "settings, polls" --> BR
    BR -- "frame" --> CD
    BR -- "settings" --> DB
    BR -- "positions (/internal)" --> BP
    BR -- "configs, subscriptions, render jobs" --> RD
    RD -- "frame" --> BR
    BR -- "linked accounts (/internal)" --> PP
    RD -- "subscriptions" --> PP
    PP -- "departures, weather, notices,<br/>energy, music, developer, parcels, podcasts" --> RD
    RD -- "configs, panel data, jobs" --> RP
    RP -- "frame" --> RD
    API --> BP
    API --> PP
    BR -- "tablets' latest states (MQTT)" --> MQ
    MQ -- "over the tailnet" --> DV
    BP -- "how it is (MQTT)" --> MQ
    PP -- "how they are (MQTT)" --> MQ

    linkStyle 3,5,9,14 stroke:#2f81f7,stroke-width:3px
```

Everything runs on the environment's cluster, where services reach each other by name and the
reverse proxy reaches the ones it routes to. Countdown's providers and render pool are there too, and reach two of this
repository's services:
- Redis, `redis:6379`.
- The broker's internal port, `countdown-server:5001`. This is gunicorn's second listener, beside 5000, and it serves the
  internal API (`/internal/*`) and nothing else. Countdown's providers call it at `BROKER_INTERNAL_URL`, with the same
  `INTERNAL_API_TOKEN`, as does the bikes map provider here.

Neither is reachable from outside the cluster. The render pool's metrics go to the cluster's Fluent Bit, which relays
them to VictoriaMetrics. To look in Redis on the host, go through its pod (see
[Redis](../README.md#redis)).

Devi runs on dev's cluster only, in another namespace, and reads production's Mosquitto from there too. So where `MQTT`
is on, Mosquitto answers on its host's Tailscale address, port 1883, and on no other; the cluster opens that port (see
[Mosquitto](../README.md#mosquitto)). The broker reaches Mosquitto by name on the cluster. Nothing
waits for either: without Mosquitto the broker starts, takes the tablets' reports and unpairs them all the same, and a
host whose Tailscale is down costs Devi its view and nothing else.

A request on the broker's internal port bypasses the reverse proxy, which is what strips and sets the login's `Remote-*` headers. So
the broker answers 404 there for any path outside `/internal` (`OnlyInternalOnItsPort`, `broker/internal_auth.py`). It
tells the ports apart by the socket's port (gunicorn's `SERVER_PORT`), never the `Host` header. Port 5000 is not
published, and the cluster's network policies (its `countdown/network-policies.yaml`) let only the reverse proxy reach
it; the other pods of the namespace reach the internal port alone.

Nothing here is published on a public address: that is the reverse proxy's 80 and 443, on the cluster.

The reverse proxy routes by name first. `api.<domain>` (`API_HOST`) is the screens' API: the screen's paths (`/api/frame`,
`/api/devices/*`) and the health check (`/api/status/health`) go straight to the broker, which checks the bearer secret
itself (the health check has none, and says nothing about the data), and anything else there is a 404.
`app.<domain>` (`APP_HOST`) is the settings site: every path asks Tinyauth
first (group `countdown`), then passes its `Remote-*` headers (`Remote-Sub`, `Remote-Name`, ...) to the broker, except
the Spotify sign-in (`/spotify/sign-in`), the `/about` page and `/static/*`, which are public. `auth.<domain>` (`LEGACY_HOST`) is the
name both shared before: it still answers the screens' API, for boards flashed then, and redirects everything else to
`app.<domain>`. The reverse proxy strips those headers from
every incoming request, and the cluster's network policies let nothing else reach the broker's port 5000, which is what
makes it safe for the broker to trust them. The broker has no user table: the Pocket ID user id is stored as a device's `owner`.

## Secrets

| Secret | Made by | Stored | Notes |
|---|---|---|---|
| **Screen secret** | the screen, on first boot | the screen's flash; the broker keeps its SHA-256 | `Authorization: Bearer` on every screen call. Ends when the screen is unlinked or forgotten, or its flash is erased. |
| **Pairing token** | both sides: `sha256("pairing:" + sha256hex(secret))` | `devices.pairing_token` | In the URL the phone is sent to after Wi-Fi setup. Safe to show, as it's one-way. |
| **Pairing code** | `flask devices code` / `unpair` | `pairing_codes`, and `v1:pairing:<device id>` for the pool to draw | 6 characters, 10 minutes, one use. |
| **Spotify tokens** | Spotify OAuth, `/auth/spotify/callback` | `spotify_tokens`, encrypted, with the scopes granted | Refreshed only in the broker, one refresh at a time for each account (`clients/spotify.py`), so no two rotate the same refresh token. Short-lived access tokens go out to the music provider (`POST /internal/providers/music/devices/<id>/spotify-token`) and to a touchscreen (`GET /api/devices/spotify/token`). The refresh token never does. |
| **Glowmarkt password** | the owner, on the account page | `glowmarkt_credentials`, encrypted | Never leaves the broker's image: the broker decrypts it for the glow provider (`GET /internal/providers/glow/targets`), which signs in with it. |
| **NRK session** | radio.nrk.no's cookies (the `Cookie` request header), which the owner copies from a browser signed in there and pastes on `/account/nrk` | `nrk_sessions`, encrypted | NRK has no sign-in for other apps, and its own asks a Turnstile check only its page passes. Keeps the cookies and the access token they renew (`_auth/web/session/token/refresh`), used by the touchscreen's podcast routes and handed to the NRK provider through the internal API (`POST /internal/providers/nrk/owners/<owner>/token`, `routes/internal/nrk.py`), which renews it in the broker one owner at a time. The cookies never leave the broker, nor go to a device, the browser or a log. |
| **Parcel API key** | the owner, on the account page | `parcel_keys`, encrypted | From the owner's own Parcel Premium account (web.parcelapp.net). Handed to the parcel provider through the internal API (`GET /internal/providers/parcel/targets`, `routes/internal/parcel.py`); never sent to the browser or logged. |
| **Spotify email and login code** | a touchscreen's owner, in the phone wizard (`POST /device/<id>/setup/api/spotify/login-email` and `login-code`), while it signs them in to Spotify on its own screen | `spotify_logins`, encrypted, one of each for each touchscreen | The email of their Spotify account and the one-time code Spotify sends to it. `GET /api/devices/spotify/login-email` and `login-code` answer each once (`no-store`, never to a web page), to the touchscreen it was left for, whose own service types it into Spotify's page. Gone once answered, after five minutes, or when the touchscreen changes hands. Never logged. |
| **Soloist API key** | a touchscreen's owner, in the phone wizard's key step (`POST /device/<id>/setup/api/soloist-key`) or in a browser on the touchscreen (`PUT /api/devices/soloist/key`) | `soloist_keys`, encrypted, one for each touchscreen | The owner's own, from their Spotify for Developers dashboard; the touchscreen's Soloist plays with it for each of its people. The one saved key that leaves the broker: `GET /api/devices/soloist/key` sends it (`no-store`, never to a web page) to the touchscreen it was saved for, which starts Spotify Soloist with it. A new one replaces it. Never shown on the site or logged. Dropped when the touchscreen changes hands; only revoking it in the dashboard ends it. |
| **`MATRIX_AS_TOKEN`** | operator | OpenBao (dev only), and the homeserver's appservice registration | The tablet clips' application service token: with it the broker acts as any `@kiosk-*` Matrix user and its bot `@clips-bot`. Never sent to a device or logged. Unset, clips are off. |
| **`MATRIX_HS_TOKEN`** | operator | OpenBao (dev only), and the registration | Required by the registration; unused, as the registration has no URL for the homeserver to push to. |
| **Tailscale OAuth client** | operator, in Tailscale's admin console (scopes `auth_keys` and `devices:core`, tag `tag:kiosk`) | OpenBao: `TAILSCALE_OAUTH_CLIENT_ID` and `TAILSCALE_OAUTH_CLIENT_SECRET` | Makes auth keys for the admin's tailnet, and removes the node of a touchscreen that is set up again (`broker/clients/tailscale.py`). Only ever sent to Tailscale; never sent to a device or logged. Unset, no keys are made. |
| **Tailscale auth key** | `POST /api/devices/tailscale/key`, by a paired touchscreen | nowhere: made by Tailscale and sent on | One use, 10 minutes, tagged, and not approved beforehand unless `TAILSCALE_PREAUTHORIZED` is set, so the touchscreen waits for the admin's approval in the tailnet. Sent (`no-store`, never to a web page) to the touchscreen, whose root service passes it to `tailscale up`. Never logged. A new key takes the place of the touchscreen's last one, which is revoked, so a touchscreen has one that works at most. |
| **`ANTHROPIC_API_KEY`** | operator, in the Claude Console | OpenBao (`countdown/anthropic`) | The broker asks Claude with it for the touchscreens (`broker/clients/claude.py`). Only ever sent to Anthropic; never sent to a device or logged. Unset, touchscreens can't ask Claude. |
| **`TELEGRAM_BOT_TOKEN`** | operator, from BotFather | OpenBao, with `TELEGRAM_ADMIN_CHAT_ID` | The bot that tells the admin a touchscreen was handed a Tailscale auth key (`broker/clients/telegram.py`). Part of Telegram's URL, so neither it nor the URL is ever logged. Unset, no one is told. |
| **GitHub token** | the owner, on the account page | `github_tokens`, encrypted | A read-only fine-grained PAT, used only by the developer provider. |
| **`CREDENTIAL_ENCRYPTION_KEY`** | operator | OpenBao | The Fernet key for the encrypted columns. Changing it makes them unreadable. The broker's alone: no provider has the broker's secrets. |
| **App keys** | operator | OpenBao | Spotify client id and secret, `TFL_APP_KEY` (only for the settings page's stop search). |
| **`BINABLE_API_KEY`** | operator, from Binable | OpenBao (`countdown/binable`), given to the broker on the clusters, as to countdown's bins provider | Asks Binable whether it has bin collection days for a household address outside Norway, as it's saved (`broker/clients/binable.py`). Only ever sent to Binable; never logged, nor is the address. Unset, Binable is asked without one, at its anonymous limit of a handful of requests. |
| **`FLASK_SECRET_KEY`** | operator | OpenBao | Signs the session cookie, which holds only the Spotify OAuth state. |
| **`DEVI_TOKEN`** | operator | OpenBao, given to the broker and Devi: the same as `MQTT_DEVI_PASSWORD` | Bearer Devi moves a touchscreen between stable and beta with, `PUT /api/admin/devices/<device_id>/update-channel`, and nothing else. |
| **`INTERNAL_API_TOKEN`** | operator | OpenBao, given to the broker, the bikes map provider and countdown's providers | Bearer the providers call `/internal/providers/*` with (`broker/internal_auth.py`). Unset, that API answers 503. Never logged; Traefik never sends `/internal/*` to the broker. |
| **`POCKET_ID_API_KEY`** | operator | OpenBao | A Pocket ID admin API key, with only the scope `users:read`: which groups a touchscreen's owner is in. |
| **Tinyauth's Pocket ID client** | operator | OpenBao | The OIDC client id and secret Pocket ID issued for Tinyauth. |
| **Pocket ID's `ENCRYPTION_KEY`** | operator | OpenBao | Encrypts what Pocket ID stores. Never changed after first start. |
| **`REDIS_PASSWORD`** | operator | OpenBao | Used by everything that talks to Redis, including countdown. |
| **`MQTT_PASSWORD`** | operator | OpenBao, given to the broker and Mosquitto | Mosquitto's user `countdown-server`, which may only write `v1/devices/+/status` and `v1/devices/+/update-channel`. |
| **`MQTT_DEVI_PASSWORD`** | operator | OpenBao, given to Mosquitto and Devi | Mosquitto's user `devi`, which may only read `v1/devices/+/status`, `v1/devices/+/update-channel` and `v1/providers/+/state`. |
| **`MQTT_PROVIDERS_PASSWORD`** | operator | OpenBao, given to Mosquitto, and to the bikes map provider and countdown's providers as their `MQTT_PASSWORD` | Mosquitto's user `providers`, which may only write `v1/providers/+/state`. |
| **`LOGS_INGEST_TOKEN`** | operator | OpenBao, given to the cluster's vmauth ([cluster](https://github.com/nvor-labs/cluster)'s `countdown/ingest.yaml`) | Bearer for the ingest paths on `logs.` and `metrics.`. The broker forwards inside the network without it. |

No credential is ever written to Redis: configs carry only flags like `glowmarkt.enabled`, and the providers write only
the data they fetched. The pairing code is the exception, in `v1:pairing:<device id>` for its ten minutes.

## Setting up a screen

Once the owner has given the screen their Wi-Fi details, two things happen at the same time: the screen registers
with the broker, and the phone is sent to the pairing page, signing in with Pocket ID on the way if it has to.

### Usually: the screen has registered by the time the phone gets there

```mermaid
sequenceDiagram
    autonumber
    participant S as ESP32 screen
    participant P as Phone
    participant A as Pocket ID
    participant B as Broker
    participant R as Redis and render pool

    P->>S: joins its setup access point, enters the Wi-Fi details
    Note over S: Makes its secret if it has none, joins the Wi-Fi
    S-->>P: redirects to /pair?t=TOKEN
    par The screen registers
        S->>B: POST /api/devices/register
        B-->>S: 201 device_id
        S->>B: POST /api/frame
        B-->>S: 404, try again in 10 s
    and The phone signs in
        P->>A: no session yet, so Tinyauth sends it to sign in
        A-->>P: back to /pair?t=TOKEN
    end
    P->>B: POST /pair/token
    Note over B: Sets the owner and names the screen (slug = device id)
    Note over B: A screen paired for the first time takes the settings its owner saved for new screens
    B->>R: writes its config, lists it, queues a render
    B-->>P: 200 paired, so the page opens the settings
    R->>R: a worker draws the first frame
    S->>B: POST /api/frame
    B-->>S: 200 the frame
```

### Rarely: the phone gets there first

```mermaid
sequenceDiagram
    autonumber
    participant S as ESP32 screen
    participant P as Phone
    participant B as Broker

    P->>B: POST /pair/token
    B-->>P: 202 waiting
    Note over P: Shows a loading screen, asks again every 2 s
    S->>B: POST /api/devices/register
    B-->>S: 201 device_id
    P->>B: POST /pair/token
    B-->>P: 200 paired, so the page opens the settings
```

From there it goes on as above. If the screen hasn't registered after 90 seconds, the page stops waiting and asks for
the pairing code instead.

### The owner walks away before pairing

If the owner isn't sent to `/pair` by the Wi-Fi setup, or doesn't finish, the screen shows a pairing code itself. The
broker issues one when the screen registers, and the render pool draws it, with a QR code to `/pair?code=…`, as the
screen's frame. A code lapses after ten minutes. While the screen is unpaired, each of its polls issues a new code if
none is live, so it always has one to show.

```mermaid
sequenceDiagram
    autonumber
    participant S as ESP32 screen
    participant B as Broker
    participant R as Redis
    participant W as Render pool
    participant P as Phone

    S->>B: POST /api/devices/register
    Note over B: Issues a code and keeps it in pairing_codes
    B->>R: writes v1:pairing:ID (config and code), lists the screen, queues a render
    B-->>S: 201 device_id
    W->>R: reads v1:pairing:ID
    W->>R: writes v1:frame:ID, the pairing screen with the code and a QR code
    S->>B: POST /api/frame
    B-->>S: 200 the pairing screen
    Note over S,B: Ten minutes pass and the code lapses
    S->>B: POST /api/frame
    Note over B: Issues a new code, as it is unpaired and has none live
    B->>R: writes v1:pairing:ID, queues a render
    B-->>S: the frame, then the new code's screen once drawn
    P->>B: POST /pair with the typed code, or the QR code's, which the page sends at once
    Note over B: Redeems the code, sets the owner and names the screen
    B->>R: deletes v1:pairing:ID, writes its config, queues a render
    B-->>P: redirects to the settings
    W->>R: writes the dashboard's frame
    S->>B: POST /api/frame
    B-->>S: 200 the frame
```

- A code works once, and a wrong one counts against the phone's IP address: too many in a row lock it out for a while.
- A code also hands a screen that already has an owner to a new one.
- A screen nobody pairs within 24 hours is forgotten, and registers again on its next call.

The screen registers on every boot and after a 401, not on every poll, but its polls keep the code live. It shows only
frames from the broker: the pairing screen is one of them.

### A touchscreen: on to its phone wizard

A touchscreen's setup goes on after pairing, on the same phone: Spotify, its Soloist key (its owner's), where it is,
Bluetooth. Those pages are the **phone wizard**, a single-page app that belongs to the-max-mix, not to the broker, so
that the phone and the touchscreen always run the same version of the setup. Each release of the-max-mix publishes it
as `wizard-<tag>.tar.gz`, with a GitHub build attestation or a signature by its pipeline in GitLab; the broker fetches a version's bundle the first time a
phone needs it, and the reverse proxy serves it.

```mermaid
sequenceDiagram
    autonumber
    participant T as Touchscreen
    participant P as Phone
    participant C as Reverse proxy
    participant B as Broker
    participant G as GitHub

    T->>P: shows a QR code: /pair/add?v=VERSION#TOKEN
    P->>B: POST /pair/token (token, version)
    Note over B: Pairs it, and keeps the version's release tag (devices.wizard_tag)
    P->>B: GET /device/ID/setup
    alt the tag's bundle is unpacked
        B-->>P: 303 /wizard/TAG/?device=ID
    else not yet
        B-->>P: a page that waits
        B->>G: download wizard-TAG.tar.gz from the release
        B->>G: its attestations, by SHA-256
        opt GitHub has none that holds up
            B->>G: download wizard-TAG.tar.gz.sigstore.json from the release
        end
        Note over B: Verified (Sigstore), then unpacked beside<br/>the others and renamed into place
        P->>B: GET /device/ID/setup/wizard, until it is ready
    end
    P->>C: GET /wizard/TAG/ (behind the login)
    C-->>P: the wizard, from the volume
    P->>B: GET /api/devices/setup?device_id=ID, POST /device/ID/setup/api/...
```

- **The version is never a path.** What the link carries is `<tag>+<commit>`; the broker takes the part before `+`
  and keeps it only if it has a release's shape (`vX.Y.Z`, or a `-beta` of it). The folder and the address are built
  from that tag (`broker/services/wizard_bundles.py`). A touchscreen that says no such version gets a page asking for
  it to be updated and scanned again: no other version's wizard stands in.
- **A bundle is verified before it is unpacked** (`broker/clients/attestations.py`). GitHub's attestations API is asked
  for the archive's SHA-256 (public, no token), and one of its attestations has to hold up: a Sigstore bundle that
  verifies against the public-good trust root (the `sigstore` library), whose certificate was issued to GitHub Actions
  for `nvor-labs/the-max-mix`, to one of that repository's workflows in a run of its `release.yml`, over a SLSA
  provenance that names the digest. A stable release has the bytes of the beta it was promoted from, so the beta's
  attestation verifies it. Only when GitHub has no attestation that holds up, the release's
  `wizard-<tag>.tar.gz.sigstore.json` is downloaded, if it has one: the signature of the-max-mix's pipeline in GitLab,
  which builds the release too, over the archive's bytes. It has to verify against the same trust root, with a
  certificate issued to GitLab.com's CI for the project `vorkinn-group/the-max-mix`, by its number as well as its
  path, to its `.gitlab-ci.yml` in a run for a release's tag on one of the project's own runners. Which tag isn't
  compared with the one asked for, since a stable release carries its beta's signature. A download or a check that fails is a failure the phone is shown, with a button to try
  again; a rate limit (60 an hour without a token, by address) is one of those.
- **Unpacking is defensive too**: only files and folders, no links, absolute paths or `..`, capped in size and count,
  into a dot-named folder beside the others (the reverse proxy hides those) which is renamed into place when it is whole.
- **One fetch a tag.** The claim is a key in Redis (`broker:wizard:<tag>`, the broker's own, not the store
  contract's), so two phones pairing at once, or two workers, share one download. It runs on a thread of its own, two
  at most at once; the phone's page asks how it stands. A claim lapses by itself if its process died, and a failure is
  remembered for ten minutes or until the phone tries again, which downloads again once a minute at most.
- **The reverse proxy serves `/wizard/*`** on the settings site from the host's `/opt/countdown-server/wizard/data`, which
  the broker mounts read-write and the reverse proxy reads, behind the same login as everything else there. The hashed files
  under a bundle's `assets/` are cached for good; its page is checked every time. The
  cluster serves it from the same folder.
- **The wizard calls the broker same-origin**, with the owner's login: `GET /api/devices/setup?device_id=` for where
  the setup stands, and `/device/<id>/setup/api/...` to act (`broker/routes/setup_api.py`). Its POSTs are JSON and
  only from this site's own pages, so another site can't act for someone signed in. `/device/<id>/setup` stays the one
  address everything returns to (Spotify's callback), and sends the phone back to the wizard. A set-up touchscreen with
  no Soloist key shows a code to `/device/<id>/soloist-key`, which sends the phone to the wizard's key step alone
  (`&step=soloist_key`).
- **What those calls take and answer is the store contract's**, as the screens' API is: countdown-api's `store.yaml`
  (the paths under `/device/{device_id}/setup/` and the `Setup…` schemas), with an example of each in its fixture
  `setup_wizard.json`. The broker's routes are declared with the contract's models and the wizard is written against
  the same file, so a change to either starts there. The location step answers data, in the shapes the kiosk's own
  routes answer it (`NearbyPostcode`, `Postcode`, `NearbyStopResult`), and the wizard draws it: the lines' colours,
  the distances, what a postcode is called.

## Steady state

```mermaid
sequenceDiagram
    autonumber
    participant S as Screen
    participant B as Broker
    participant D as Redis
    participant W as Render pool

    loop on the minute, or sooner when a job is queued
        W->>D: read v1:config:ID and its panels' data
        W->>D: write v1:frame:ID if the picture changed
    end
    loop every Retry-After seconds
        S->>B: POST /api/frame with If-None-Match, logs and metrics
        B->>D: read the frame's etag and the screen's pace keys
        B-->>S: 200 with the frame, or 304, with Retry-After
    end
    loop every minute, in each broker worker
        B->>D: rewrite what differs of the configs and the screen list
    end
```

- The broker reads the frame's 48 KB only for a `200`. It keeps no copy: with no record (Redis restarted, say) the
  screen gets a `404` and keeps its picture until the pool draws it again, within the minute.
- The screen's logs and metrics are forwarded to VictoriaLogs and VictoriaMetrics in the background
  (`broker/services/telemetry.py`), as the numbers and logs of a touchscreen kiosk's health report are
  (`POST /api/devices/health`, every 15 minutes or so). Its latest state is published to Mosquitto, for Devi
  (`broker/services/device_status.py`).
- `devices.last_seen_at` and `display_last_seen_at` move with the screen's calls, at most once a minute.

## Saving settings

```mermaid
sequenceDiagram
    autonumber
    participant P as Phone
    participant B as Broker
    participant D as Redis
    participant W as Render pool

    P->>B: POST /device/ID (a screen's settings) or /account (the logins)
    Note over B: Saves device_config, or the account's logins
    B->>D: rewrite v1:sub sets, then PUBLISH v1:sub:changed
    B->>D: write the configs that changed
    B->>D: queue a render for each screen that changed
    B-->>P: 302 back to the settings page
    W->>D: takes the job and redraws at once
```

A screen's page saves only that screen's settings, and switches each service on or off for it. The logins are the
account page's (`routes/account.py`): a change to one clears what the providers made from the last one and queues a
render of every screen of the user's.

The providers wake on `v1:sub:changed` and fetch anything new straight away. If Redis can't be written, the save
still succeeds: the minute's rewrite catches up on the configs, and the subscriptions are written again on the next
save, broker restart or `flask config publish`.

## Quiet screens and deletion

- A screen not seen for 24 hours is left out of `v1:render:screens`, so nothing is drawn for a screen that's off. It's
  listed again (with a render queued) within a minute of its next poll.
- `flask devices forget` deletes the device and everything hanging off it, and its keys in Redis. The screen's next
  poll is a `401`, so it registers again as a new device with the same pairing token; its owner pairs it again.
- `flask devices unpair` clears the owner and issues a new code, which the pool draws. `--config` also resets the
  settings and deletes the frame. The linked services are the owner's account's, so they stay.

## Pace

How long a screen sleeps after each poll is worked out in one place, `broker/services/pace.py`, from the broker's
clock (the ESP32 has none), and sent as `Retry-After` on every frame answer.

- Renders land on the minute, and the screen polls twice as often, 3 s after each half-minute (about :03 and :33), so
  an out-of-cycle render shows within about 30 seconds.
- A provider whose data is bursty writes a pace hint, `v1:pace:<source>:<id>`, with a short TTL. The developer
  provider writes 20 s while a release is running, and the music provider while Spotify plays (it then fetches the
  track's position, `/me/player/currently-playing`, every 20 s and queues a render after each write; the queue and
  the rest stay a minute apart). The broker reads the hints for the screen's panels on each poll;
  the shortest live one (at least 20 s) replaces the minute, so the screen polls every 10 s. When the key lapses, the
  screen goes back to the half-minute.
- A slot under 5 s away is skipped for the next, and every answer starts from the clock again, so network delay never
  adds up.
