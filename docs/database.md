# The database

One SQLite file, `data/broker.db` (`/app/data/broker.db` in the container), owned by the broker: no other container
opens it, so it runs in WAL mode (see [One owner, in WAL mode](#one-owner-in-wal-mode)). The schema is
`broker/models.py`; Alembic migrations (`broker/migrations/`) run under a file lock when the app starts. Timestamps are
UTC. Frames aren't here: the render pool keeps them in Redis.

```mermaid
erDiagram
    devices ||--o| device_config : "settings"
    devices ||--o{ pairing_codes : "codes"
    devices ||--o{ pending_pairings : "held for sign-ups"
    devices ||--o| renderer_assignments : "slug"
    devices ||--o{ device_users : "owner and members"
    devices }o..o| spotify_tokens : "owner's Spotify"
    devices }o..o| apple_music_tokens : "owner's Apple Music"
    devices }o..o{ apple_music_plays : "owner's play log"
    devices }o..o| glowmarkt_credentials : "owner's energy"
    devices }o..o| github_tokens : "owner's developer panel"
    devices }o..o| parcel_keys : "owner's parcel notices"
    devices }o..o| nrk_sessions : "owner's NRK podcasts"
    devices ||--o| soloist_keys : "a touchscreen's Soloist key"
    devices ||--o| touchscreen_setups : "a touchscreen's setup"
    devices }o..o| screen_defaults : "owner's settings for new screens"
    devices |o..o{ clips : "a touchscreen's inbox (no FK)"
    devices |o..o| clip_kiosks : "its Matrix user (no FK)"
    devices }o..o{ clip_rooms : "a pair's Matrix room (no FK)"

    devices {
        string device_id PK "token_hex(6)"
        string display_secret_hash UK "SHA-256 of the screen's secret"
        string pairing_token UK
        datetime created_at
        datetime paired_at "NULL until paired"
        string device_name "friendly name"
        datetime last_seen_at
        datetime display_last_seen_at
        string type "epaper or touchscreen"
        string update_channel "stable or beta; a touchscreen's, set by an admin"
        string wizard_tag "release tag of a touchscreen's phone wizard; NULL without"
    }
    device_users {
        string device_id PK, FK
        string user_id PK "Pocket ID user id"
        string role "owner or member; one owner a device"
    }
    device_config {
        string device_id PK, FK
        string clock_format "24h or 12h"
        string language "en or nb"
        string style "airy, hero or card"
        string weather_location "the place's name"
        int weather_place_id "Open-Meteo id"
        string weather_place_name
        string weather_place_label
        string weather_country_code
        float weather_lat
        float weather_lon
        string weather_design "columns, timeline, overview or poster"
        string layout "null for the screen's default, or a store contract layout"
        string postcode "UK or Norwegian, or a US ZIP code"
        bool spotify_enabled
        bool apple_music_enabled
        bool developer_enabled
        bool parcels_enabled
        bool energy_enabled
        json tfl_stop_ids "TfL and Entur ids"
        json lights "a touchscreen's Home Assistant lights, or null"
        json bikes "a touchscreen's bike share (on, and its position), or null"
        string orientation "vertical or horizontal"
        int width
        int height
    }
    pairing_codes {
        string code PK
        string device_id FK
        datetime expires_at
    }
    pending_pairings {
        string user_id PK "the sign-up's Pocket ID user"
        string device_id FK
        datetime expires_at
        string wizard_tag "the release the sign-up's link named"
    }
    renderer_assignments {
        string id PK
        string device_id FK, UK
        string slug UK
        datetime created_at
    }
    spotify_tokens {
        string user_id PK "the owner"
        string refresh_token
        string access_token
        float expires_at
    }
    apple_music_tokens {
        string user_id PK "the owner"
        string token_encrypted
        json seen_ids
    }
    apple_music_plays {
        int id PK
        string user_id "the owner"
        datetime played_at
        string song_id
        string artist
        json track
    }
    glowmarkt_credentials {
        string user_id PK "the owner"
        string username
        string password_encrypted
    }
    github_tokens {
        string user_id PK "the owner"
        string token_encrypted
    }
    parcel_keys {
        string user_id PK "the owner"
        string key_encrypted
    }
    nrk_sessions {
        string user_id PK "the owner"
        string nrk_user_id "NRK's sub"
        string cookie_encrypted "radio.nrk.no Cookie header"
        string access_token_encrypted
        float expires_at
    }
    soloist_keys {
        string device_id PK "the touchscreen"
        string key_encrypted
    }
    touchscreen_setups {
        string device_id PK "the touchscreen"
        string spotify_code_challenge "with its client id and scope"
        datetime spotify_answered_at
        boolean spotify_signed_in
        string soloist_device
        boolean soloist_signed_in
        datetime location_done_at
        boolean phone_paired
        datetime finished_at
    }
    clip_kiosks {
        string device_id PK "the touchscreen"
        string displayname "last set on @kiosk-<device id>"
    }
    clip_rooms {
        string device_a PK "the lower device id"
        string device_b PK
        string room_id "Matrix's"
    }
    clips {
        string id PK "random; one per recipient"
        string sender_device_id
        string recipient_device_id
        string room_id
        string event_id "the message, as its sender"
        string mxc "the file, shared by a clip's recipients"
        string kind "audio or video"
        int duration_ms
        int size
        datetime sent_at
        datetime heard_at
        datetime deleted_at "out of the inbox; purged later"
        datetime redacted_at
    }
    screen_defaults {
        string user_id PK "the owner"
        string type PK "epaper or touchscreen"
        json settings "by device_config column"
        datetime saved_at
        string source_name "the screen they were saved from"
    }
```

| Table | One row per | Notes |
|---|---|---|
| `devices` | screen | Created when the screen registers. Who it's linked to is in `device_users`. `last_seen_at` and `display_last_seen_at` are updated at most once a minute; the latter decides whether the pool still draws the screen. `update_channel` is which releases a touchscreen's updater installs: `stable` for every device until an admin moves it. `wizard_tag` is the release tag of the version a touchscreen said it runs when it was last paired (`services/wizard_bundles.py`), which is the phone wizard its owner's phone is sent to (`/wizard/<tag>/`): set by each pairing (to none for a link with no version a release has), and cleared when the touchscreen changes hands. |
| `device_users` | screen | A user linked to a device, with a role: its one `owner` (a partial unique index allows one), or a `member` (none yet). An e-paper screen has just its owner's row. The user id is a plain string (there's no users table). `Device.owner` reads and sets the owner's row, in Python and in queries. |
| `device_config` | screen | Created at registration with the size the screen reported. `tfl_stop_ids` holds TfL and Entur (`NSR:...`) stops in the owner's order. |
| `pairing_codes` | live code | 10 minutes, one use. Expired codes are swept whenever a new one is issued. |
| `pending_pairings` | sign-up holding a device | A sign-up that entered a device's code (or came with its pairing token) but hasn't signed in yet: the device becomes theirs when they do (`services/pairing.claim_pending`). One a user; expired ones are swept when the next is made. |
| `renderer_assignments` | paired screen | The screen's slug (its device id), which names it in `v1:render:screens` and in metrics. It never changes. |
| `spotify_tokens` | linked Spotify account | Plaintext, with the scopes Spotify granted (`scope`, null for a link made before touchscreens). Refreshed by the music provider and the touchscreen token route. |
| `apple_music_tokens` | linked Apple Music account | The token is encrypted. `seen_ids` is how far the play log has got. |
| `apple_music_plays` | play seen | Apple Music has no top lists, so the music provider logs plays and counts them. |
| `glowmarkt_credentials` | linked Glowmarkt account | The password is encrypted. |
| `github_tokens` | developer panel token | Encrypted. |
| `parcel_keys` | parcel notices Parcel API key | Encrypted. |
| `nrk_sessions` | linked NRK account | radio.nrk.no's session (`services/nrk_session.py`): its cookies (the `Cookie` header a signed-in browser sends), pasted on `/account/nrk`, and an access token, both encrypted, the token's expiry and NRK's id for the person. The token is renewed with the cookies before it expires, by the NRK provider and the touchscreen's podcast routes; a session NRK refuses to renew is deleted. |
| `soloist_keys` | touchscreen with a key | Its one Spotify Soloist API key, its owner's, encrypted, sent only to the touchscreen it was saved for. A new one replaces it; dropped when the touchscreen changes hands. |
| `touchscreen_setups` | touchscreen that has reported on its setup | What a touchscreen's setup needs kept, so that it and its owner's phone show the same step (`services/touchscreen_setup.py`): the PKCE challenge of its first Spotify sign-in (never the verifier), what the touchscreen reports (its Spotify sign-in done, its Soloist's name and sign-in, its phone paired, finished) and what the phone's wizard did (back from Spotify, location saved or skipped). Made by its first report, before it is paired; reset when it changes hands. |
| `clip_kiosks` | touchscreen with a Matrix user | `@kiosk-<device id>`, which the broker made on the homeserver as the clips' application service (`services/clips.py`), and the display name last set on it, so a renamed touchscreen's is set again. |
| `clip_rooms` | pair of touchscreens that have sent each other a clip | The unencrypted Matrix room their clips go through, made by the first to send. |
| `clips` | clip and recipient | A row in a touchscreen's inbox: the homeserver keeps the file (`mxc`) and the message (`event_id`). A delete only sets `deleted_at`; every 15 minutes `clips.purge` redacts the message of each deleted or week-old row (`redacted_at`), has the file deleted once no row that's kept has it, and drops the rows. |
| `screen_defaults` | user and device type | The settings the user's new screens of that type start with: a snapshot of one screen's `device_config` columns (`services/screen_defaults.py` says which), applied the first time the user pairs with a screen. Not linked to the screen it was saved from. |

- **Accounts.** The six login tables are keyed by the user id of a device's owner (`device_users`), not by screen: a login serves all
  of a user's screens, and each screen's own `*_enabled` column in `device_config` says whether it shows that service
  (`services/accounts.py`). The providers still work screen by screen, reaching a screen's login through its owner.
  Unpairing or forgetting a screen leaves its owner's logins alone.

- **Encryption.** The encrypted columns use Fernet with `CREDENTIAL_ENCRYPTION_KEY`. The screen secret is stored as an
  unsalted SHA-256, which is enough for a long random string. The pairing token, pairing codes and Spotify tokens are
  in the clear.
- **Deleting.** Every table but the logins and the clips' hangs off `devices`. The clips' tables have no foreign key, so
  a forgotten touchscreen's clips are still purged from Matrix when they expire. The ORM cascades (every table's
  relationship on `Device` has `cascade="all, delete-orphan"`), so `flask devices forget` removes the device and all its
  rows. SQLite enforces the foreign keys; the newer tables' (`device_users`, `pending_pairings`, `soloist_keys`,
  `spotify_sign_ins`, `touchscreen_setups`) are `ON DELETE CASCADE` too, while `device_config`, `pairing_codes` and
  `renderer_assignments` rely on the ORM alone, so a Core `delete(Device)` would fail on them.
- **Resetting.** `flask devices unpair --config` replaces `device_config`, so its width and height go back to the column
  defaults (480x800), not the size the screen registered with. Registering again doesn't update them.
- **Rate limits** for `/pair` codes and `/api/devices/register` are in memory, per IP, and reset on restart. They
  assume a single gunicorn worker.

## One owner, in WAL mode

Only the broker opens `broker.db`. The providers (the bikes map provider here, and countdown's) ask it over its
internal API (`/internal/providers/*`, `broker/routes/internal`) for what they need from the database, and post back
what they'd write. The bikes map provider doesn't mount the data volume (`tests/test_compose.py` checks) or import the
database code (`tests/providers/test_no_database.py` checks), and countdown's are another project's containers.
The credentials stay in the broker too: the providers have neither `broker.env` nor `CREDENTIAL_ENCRYPTION_KEY`.

With one process on the file, it runs in SQLite's write-ahead log mode. Every connection sets, in
`db._configure_sqlite` (`tests/test_db.py` checks):

| Pragma | Value | Why |
|---|---|---|
| `foreign_keys` | `ON` | SQLite doesn't enforce them otherwise. |
| `busy_timeout` | `5000` | A write that finds another under way waits up to 5s for it, then fails with "database is locked". |
| `journal_mode` | `WAL` | Readers don't block the writer, nor the writer readers: a reader sees the database as it was when its transaction began. Kept in the file itself, so the first connection after an upgrade converts it. |
| `synchronous` | `NORMAL` | WAL's usual setting: commits are synced at checkpoints, not each one. A power cut can lose the last commits, never corrupt the file. |

Beside `broker.db` there are now `broker.db-wal` (commits not yet checkpointed into the file) and `broker.db-shm` (the
WAL's index, which every reader writes). Hence:

- **No reader on a read-only mount.** A WAL reader has to write `-shm`, so the read-only mounts the providers had are
  gone. The dev db-viewer reads a copy instead: the broker writes one every minute (`services/db_viewer.py`, started
  by `gunicorn.conf.py`) into the `db_viewer_snapshot` volume, which the viewer mounts read-only.
- **Copies use the backup API.** `broker.db` alone can be missing the latest commits, which may still be in `-wal`. A
  copy is made with SQLite's backup API, which reads both as one transaction, and is then switched out of WAL mode so
  it is a single file (`db.copy_to`): the pre-migration copies (`broker.db.bak-<revision>`) and the db-viewer's are made
  that way. To take one by hand while the broker runs:

  ```sh
  docker exec countdown-server python -c 'from pathlib import Path; from broker import db; db.copy_to(Path("/app/data/broker.db.copy"))'
  ```

  A host backup of `/opt/countdown-server/data` should take such a copy, or stop the broker first (its last connection
  closing checkpoints the WAL into `broker.db` and removes `-wal` and `-shm`).
- **Restoring.** Stop the broker, delete `broker.db-wal` and `broker.db-shm` if they're there, then copy the backup over
  `broker.db`. A `-wal` left beside a restored file would be replayed onto it.

### Going back to the rollback journal

An image from before the providers left the database (before Wave 3 of `docs/internal-token-api-plan.md`) mounts the
data volume read-only in four providers, which can't read a WAL database, and gives all six `broker.env`; its
`docker-compose.yml` does both. To deploy one, convert the database back first, with the broker stopped so nothing
holds it open:

```sh
docker compose stop countdown-server
docker run --rm -v broker_data:/app/data ghcr.io/nvorkinn/countdown-server:<current tag> \
  python -c 'import sqlite3; c = sqlite3.connect("/app/data/broker.db"); print(c.execute("PRAGMA journal_mode = DELETE").fetchone()); c.close()'
```

It prints `('delete',)`, and `-wal` and `-shm` are gone. Then deploy the older tag. The image has no `sqlite3` command,
hence Python's. A newer image converts it back to WAL on its first connection.
