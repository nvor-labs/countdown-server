# countdown-server

The backend for **countdown**, the e-paper screens (an ESP32 driving a Waveshare panel) whose frames are drawn by
[countdown](https://github.com/nvor-labs/countdown)'s render pool. It:

- registers screens and pairs each with its owner's login;
- hosts the settings site at **https://app.countdown.run**, and the screens' API at **https://api.countdown.run**;
- holds every account a screen's owner links (Spotify, Glowmarkt, GitHub, Parcel, NRK), and hands
  countdown's providers, which use them, only what each fetch needs over its internal API, so no stored credential
  leaves the broker;
- writes each screen's config and subscriptions to Redis for countdown, and serves each screen the frame the render
  pool drew;
- has the shared infrastructure beside it: the login (Tinyauth and Pocket ID), Redis, VictoriaLogs and
  VictoriaMetrics, all upstream's images. The reverse proxy (Traefik) and the log collector (Fluent Bit) are the
  cluster's, in [cluster](https://github.com/nvor-labs/cluster). Production runs on the Oracle Cloud ARM host, on a k3s
  cluster of its own (see [Promoting to production](#promoting-to-production)); dev runs on the home server
  (`nikolai-server`), mostly on its k3s cluster (see [Dev on the cluster](#dev-on-the-cluster)).

[docs/architecture.md](docs/architecture.md) shows how the pieces fit together and which secret is which;
[docs/database.md](docs/database.md) has the tables.

## Services

Everything runs from `docker-compose.yml` on one host, as the Compose project `countdown-server`, with its data in the
host's `/opt/countdown-server/`.
Routes and access rules are Docker labels on the service they belong to, not a separate Caddyfile; see
[The edge](#the-edge). That is the Compose setup: production runs on a k3s cluster instead, and dev mostly does (see
[Deploying](#deploying)). The Compose setup has no reverse proxy of its own any more: the image of the one that read
the labels, Caddy, is no longer built here.

| Service | What it does |
|---|---|
| `countdown-server` | The Flask app (gunicorn on port 5000 of the `edge` network, and on 5001, the internal API only, for the providers, countdown's among them on the `countdown_internal` network). State is one SQLite file, `data/broker.db`, in WAL mode, which only the broker opens (see [docs/database.md](docs/database.md)). |
| `bikes-map-provider` | Cuts the Bikes tab's map round each touchscreen's bike-share position (`broker/providers/bikes_map.py`) into the `countdown_bikes_map` volume, which the broker serves `GET /api/devices/bikes/map` from: when a position is new, and again monthly. |
| `countdown-tinyauth`, `countdown-pocket-id`, `socket-proxy` | The login in front of protected routes, the passkey-only identity provider behind it, and the read-only Docker socket proxy that Tinyauth and Telegraf use. |
| `redis` | The store shared with countdown. A cache only: nothing on disk. Reached as `redis` on the compose network and, by countdown, on `countdown_internal`; not published. |
| `victoria-logs`, `victoria-metrics` | Logs and metrics from every container, the render pool and the screens. What sends the containers', the host's and the render pool's is the cluster's Fluent Bit ([cluster](https://github.com/nvor-labs/cluster)): nothing in this file does. |
| `redis-viewer` | [Redis Insight](https://redis.io/insight/) on the store, in the compose profile `redis-viewer` (dev/QA only; see [Redis](#redis)). |
| `mosquitto`, `mosquitto-tailnet` | The tablets' latest states over MQTT, for Devi, and the way in to them: port 1883 of this host's Tailscale address. In the compose profile `mqtt` (see [Mosquitto](#mosquitto)). |
| `telegraf` | The state and health of every container on this host, published to Mosquitto for Devi. In the compose profile `mqtt` (see [The hosts' containers, for Devi](#the-hosts-containers-for-devi)). |

The bikes map provider runs the broker's own image with another command, but none of the broker's secrets and no
database: it asks the broker over its internal API (`/internal/providers/*`, `broker/routes/internal`) for the
positions to cut, and the broker is the only one that opens the SQLite file. It wakes at once when a config is saved
(`v1:sub:changed`).

The other providers, for energy (Glowmarkt), music (Spotify), the developer panel (GitHub and AI
plans), parcels and NRK podcasts, are countdown's (`providers/src/countdown_providers/` in
[nvor-labs/countdown](https://github.com/nvor-labs/countdown)), which moved them from here.
They ask the same internal API, over the Docker network `countdown_internal`, for the
screens to fetch and the credentials to fetch with, which the broker decrypts or refreshes for them.

## The screen API

A screen generates a long random secret on first boot and keeps it. The broker stores only its SHA-256, which
identifies the device. Two calls are all a screen needs:

1. **`POST /api/devices/register`** `{"secret", "width", "height", "format"}`, on every boot and after any 401.
   `format` is the format the screen takes its frame in, `mono-1bpp-packed` or `png`; the renderer draws in it. A
   touchscreen also sends `"type": "touchscreen"` and no `format` (see [Touchscreens](#touchscreens)). A new
   secret becomes a device at once (`201 {device_id}`); a known one is a `200`, which changes nothing. Anyone can call
   it, so it's throttled: 5 calls a minute per IP (`429` with `Retry-After`), at most 20 unpaired screens at once
   (`503`), and a screen still unpaired after 24 hours is dropped.
2. **`POST /api/frame`** with `Authorization: Bearer <secret>` and `If-None-Match`, in a loop, sleeping for each
   answer's `Retry-After`:

| Answer | Meaning |
|---|---|
| `200` | The 1-bit frame (800x480, 48,000 bytes) with its `ETag`. |
| `304` | Unchanged. |
| `404` | No frame yet (not paired, or Redis restarted). `Retry-After` is at most 10 s. |
| `401` | Unknown secret (the device was forgotten or unlinked, or sat unpaired for over 24 hours): register again. |

`Retry-After` wakes the screen just after each half-minute (about :03 and :33), as renders land on the minute, or every
10 seconds while a provider's data is bursty. The broker works it out (`broker/services/pace.py`); see
[Pace](docs/architecture.md#pace).

The body of the poll carries the screen's report: `{"metrics": "<InfluxDB line protocol>", "logs": [...]}`. The broker
forwards metrics to VictoriaMetrics (replacing `{device_id}` in them) and logs to VictoriaLogs, in the background; a
failure never fails the poll.


### Touchscreens

A touchscreen draws itself, so the render pool never draws it and it has no frames (`POST /api/frame` is a `409`). It
registers like an e-paper screen, with its size and `"type": "touchscreen"`, then polls
**`GET /api/devices/config`** with `Authorization: Bearer <secret>`: its config (the store contract's
`ConfigResponse`, a `TouchscreenConfig`), with its own settings in `style` (skin, colour) and `display` (screen sleep,
brightness and quiet hours). `display` always has its `brightness` (a percentage, 10 to 100; 100 until it's set, and
only a touchscreen whose `brightness_control` is true uses it) and its `quiet_hours` (`on`, and `start` and `end` as
minutes after midnight in the touchscreen's own time; off, from 22:00 to 07:00, until they're set).
It never gets a pairing code: it's paired by its pairing token. Its owner changes them on its settings page, which
shows them instead of the pool's style, layout and orientation, and saves the config whole. The touchscreen's own
settings panel saves with **`PUT /api/devices/config`**: the whole config as it got it, with only `clock_format`,
`language`, `style` and `display` changed (anything else is a `400`, and a device not yet paired a `409`); a field it
leaves out, as one from before its contract had it (the brightness and quiet hours in `display` too), is kept as saved.
A `401` means register again.

It plays its owner's Spotify itself (the Max Mix's Web Playback SDK), with the Spotify link on its owner's Account page.
**`GET /api/devices/spotify/token`** answers it a short-lived access token in Spotify's own shape (`SpotifyAccessToken`:
`access_token`, `expires_in`, `scope`), renewed here when it has under 10 minutes left; the refresh token and the app's
secret never leave the broker. `404` means the account hasn't linked Spotify, and `403` that the link predates
touchscreens and lacks their scopes: the Account page then asks to reconnect it.

**Spotify Soloist key.** Soloist runs on the touchscreen's Pi and takes an API key at every start. A touchscreen has
one key, its owner's, which its Soloist plays with for each of its people (`broker/services/soloist.py`). The owner
makes it in their Spotify for Developers dashboard and pastes it on their phone, in the phone wizard's key step
(`POST /device/<id>/setup/api/soloist-key`, below): during the setup, or after it from the code the touchscreen shows
when it has none, which opens **`/device/<id>/soloist-key`** behind the login. That page sends the phone to the
wizard's key step alone (`/wizard/<tag>/?device=<id>&step=soloist_key`), waiting for the wizard as the setup does, or
says the touchscreen already has a key. A new key replaces the one it had. The key is stored encrypted and never
shown again.

- **`GET /api/devices/soloist`** answers whether the touchscreen has its key saved (`SoloistKeyStatus`), never the
  key.
- **`GET /api/devices/soloist/key`** answers the key (`SoloistApiKey`), the one saved key the broker sends out.
  `Cache-Control: no-store`, and never answered to a web page, the touchscreen's own included (no CORS headers,
  broker/cors.py): its local service asks for it, not its page. `404` with none saved.

A touchscreen is only ever sent the key saved for it, so a device anyone registers gets no one else's. Both are a
`409` for a device that isn't a paired touchscreen. A touchscreen that changes hands or is unpaired loses its key. A
key the touchscreen was already sent it still has: its owner revokes it in their Spotify for Developers dashboard.

A paired touchscreen joins the admin's tailnet by itself, so the admin can reach it for maintenance wherever it lives:

- **`POST /api/devices/tailscale/key`** answers a new Tailscale auth key (`TailscaleKey`), which the touchscreen's root
  service passes to `tailscale up`. The broker makes it with Tailscale's API and an OAuth client of the tailnet
  (`TAILSCALE_OAUTH_CLIENT_ID` and `TAILSCALE_OAUTH_CLIENT_SECRET`, with the scope `auth_keys` and the tag
  `TAILSCALE_KIOSK_TAG`, `tag:kiosk` by default): one use, ten minutes, tagged. A new key takes the place of the
  touchscreen's last one, which is revoked first, so a touchscreen has one key that works at most. Unless `TAILSCALE_PREAUTHORIZED` is set
  the key doesn't approve its device, so with device approval on in the tailnet the touchscreen waits there until the
  admin approves it. `Cache-Control: no-store`, and never answered to a web page (no CORS headers). `409` for a device
  that isn't a paired touchscreen (anyone can register a device, but pairing takes a login), `503` while the OAuth
  client is unset, and `502` when Tailscale won't make the key. Tailscale sends no notice that a device waits for
  approval, so once the key is handed over the broker tells the admin on Telegram which touchscreen is joining and
  where to approve it (`TELEGRAM_BOT_TOKEN` and `TELEGRAM_ADMIN_CHAT_ID`; unset, no one is told). A message that
  can't be sent is logged and changes nothing for the touchscreen.

**Tablet clips.** A touchscreen records a voice or video clip (WebM, at most 60 s and 20 MB) and sends it to any other
paired touchscreen on the server, which finds it in its inbox for 7 days (`broker/services/clips.py`). An inbox holds 50
clips: a new one over that pushes out the oldest heard one, or the oldest. The clips go through Matrix: the broker is an
application service on the homeserver (Continuwuity, `MATRIX_URL`), which acts as each touchscreen's own Matrix user,
`@kiosk-<device id>:<MATRIX_SERVER_NAME>`, made the first time it sends or is sent one and named as the touchscreen is.
Each pair has one unencrypted private room, made by whichever sends first; a clip is uploaded once and sent as an
`m.audio` (a voice message) or `m.video` message into the room of each recipient. The broker keeps its own index of them
(`clips`), so the inbox never asks Matrix, and the touchscreen never holds a Matrix credential: it calls these with its
own secret.

- **`GET /api/devices/clips/recipients`** (`ClipRecipients`): every other paired touchscreen, by name.
- **`POST /api/devices/clips`**, a multipart form (`file`, `kind` `audio` or `video`, `duration_ms`, a `recipients`
  part each): `201` `ClipSent`, once every recipient has it; `400` for a form it can't send (a file that isn't WebM,
  a recipient that isn't on the list), `413` over 20,000,000 bytes, `502` when Matrix fails, which sends it to no one.
- **`GET /api/devices/clips`** (`ClipInbox`): the clips sent to it, newest first, until they expire or it deletes them.
- **`GET /api/devices/clips/{id}/media`**: the clip's file (`audio/webm` or `video/webm`, `no-store`), streamed from
  the homeserver; the touchscreen fetches it into a Blob, as a `<video>` can't send its secret.
- **`POST /api/devices/clips/{id}/heard`** (`204`), and **`DELETE /api/devices/clips/{id}`** (`204`, for any id).

All six are a `409` for a device that isn't a paired touchscreen, and a `503` while clips are off (no
`MATRIX_AS_TOKEN`, as in prod, which can't reach the homeserver). Every quarter of an hour each broker process
(`gunicorn.conf.py`, `clips.start_purge`) cleans up after the clips that have expired or been deleted: it redacts each
one's message, has the homeserver delete the file once no inbox has it, and drops the rows. No client API deletes
media, so the bot (`@clips-bot`, the registration's sender) sends `!admin media delete-list` into the admin room
(`#admins:<server name>`) with the files' URIs, which takes it being a homeserver admin; until it is, the expired
clips' rows and files wait.

To set it up on a homeserver (dev's, on the home server's `edge` network):

1. Make two random tokens (`python -c "import secrets; print(secrets.token_urlsafe(48))"`) and save them in
   OpenBao as the keys `as_token` and `hs_token` of `secret/countdown/dev/matrix` (`MATRIX_AS_TOKEN` and
   `MATRIX_HS_TOKEN` of `broker.env` in `secrets-map.json`).
2. As a homeserver admin, send this in the admin room (`#admins:vorkinn.org`), the tokens filled in:

   ````
   !admin appservices register
   ```yaml
   id: countdown-clips
   url: null
   as_token: <MATRIX_AS_TOKEN>
   hs_token: <MATRIX_HS_TOKEN>
   sender_localpart: clips-bot
   rate_limited: false
   namespaces:
     users:
       - exclusive: true
         regex: "@kiosk-.*:vorkinn\\.org"
     aliases: []
     rooms: []
   ```
   ````

3. Make the bot an admin, so it can delete the clips' files: `!admin users make-user-admin @clips-bot:vorkinn.org`.
4. Deploy, so the broker has the tokens.

**`GET /api/devices/account`** answers which services its owner's account has linked (`DeviceAccount`: `parcel`,
`spotify` and `nrk`, each `{"linked": true|false}`), and never a login or key. The links are the account's, so they aren't in the
config, whose `parcels.enabled` is off both while the screen's switch is off and while the account has no Parcel key:
with this a touchscreen's settings tell the two apart, and say how to set Parcel up. `409` until the device is paired.

It draws its own weather, arrivals and notices from what countdown's providers keep in Redis for the render pool, which
the broker reads for it (`broker/services/panels.py`), for the config it published to `v1:config:<device id>`:
**`GET /api/devices/weather`** (`DeviceWeather`: the place's stored Open-Meteo forecast, `v1:weather:<key>`),
**`GET /api/devices/arrivals`** (`DeviceArrivals`: each stop's departures, `v1:departures:<stop id>`, in the owner's
order) and **`GET /api/devices/notices`** (`DeviceNotices`: TfL's line statuses and station disruptions at its TfL
stops, Entur's situations at its Entur stops (`v1:notices:entur:<stop id>`); for a UK postcode, TfL's roads, the
Environment Agency's flood warnings (`v1:notices:floods:<place>`), the Met Office's warnings and the bank holidays; for
a Norwegian one, MET Norway's weather warnings whose area covers where it is (`v1:notices:metalerts`, for all of Norway,
narrowed to its `v1:location:<place>` in both languages, as countdown's notice board narrows them); for a postcode in
any country with its household's address set, its bin collection days (`v1:bins:<SHA1 of its v1:sub:address member>`);
with TfL stops or a UK postcode, every Tube line's status, `v1:notices:tfl-network`; and with parcels switched on in
its config, the
parcel provider's `v1:parcels:<device id>`, which its owner turns on in the tablet's Parcels section). Each value is
answered as its provider stored it (the store contract's keys and schemas), not worded as notices; one that's missing,
or that the contract's model won't read, is `null` (and so are the weather warnings while its place isn't known). A device that isn't paired is a `409`, and Redis being down a `503` with
`Retry-After`.

Its bikes card and Bikes tab show the shared bikes and scooters near its config's `bikes.position`, which the setup's
location step sets (the phone's own position, else the postcode's) and its owner can move on its settings page:
**`GET /api/devices/bikes`** (`DeviceBikes`: `v1:bikes:<position>` as the bike-share
provider stored it, the position rounded to 4 decimal places as `v1:sub:bikes` has it). `{"bikes": null}` with bike
share off, with no position set, or with nothing stored there yet; a `409` and a `503` as for the panels. Not in
getFeed: the touchscreen asks for it once a minute. A position says where its home is, so none is ever logged.

The Bikes tab draws its map from **`GET /api/devices/bikes/map`** (getBikesMap): a PMTiles archive (spec version 3) of
Protomaps' basemap (schema version 4) about 1.5 km each way round the same rounded position, zoom 12 up to the build's
own maximum (15 in Protomaps' v4 builds; the tablet overzooms past it). The tablet reads it with the pmtiles JS
library's FetchSource, in byte ranges: a `Range: bytes=a-b` is answered `206` with those bytes and `Content-Range`, one
starting past the end (or that isn't one range of bytes) `416` with `Content-Range: bytes */<size>`, and a request
without one with the whole archive (`200`); always with `Accept-Ranges: bytes`, `application/vnd.pmtiles` and a
strong `ETag` that changes with each cut. CORS lets the tablet's page send `Range` and read `ETag`, `Content-Range` and
`Accept-Ranges`. A `404` with bike share off, no position set, or no map cut yet; a `409` and a `503` as for getBikes.

The maps are cut by the `bikes-map-provider` (`broker/providers/bikes_map.py`, `broker/services/bikes_map.py`) with
the `pmtiles` CLI ([go-pmtiles](https://github.com/protomaps/go-pmtiles), a pinned release checked against its
SHA-256 in the `Dockerfile`), from the newest daily planet build of schema 4 in
[Protomaps' list](https://build-metadata.protomaps.dev/builds.json) (`https://build.protomaps.com/<YYYYMMDD>.pmtiles`),
reading only the ranges it needs: a few MB in seconds. It asks the broker for the positions
(`GET /internal/providers/bikes-map/positions`, read from the database, not `v1:sub:bikes`, which a Redis restart
empties) every hour and when a config is saved (`v1:sub:changed`), cuts each one
with no map yet and each map older than 30 days, and deletes the maps of positions no touchscreen is around any more.
A cut is written beside its place and renamed into it, so the broker never serves half of one; one that fails keeps
the last map and is tried again after half an hour. The maps are in the `countdown_bikes_map` volume (the provider
writes it, the broker mounts it read-only at `BIKES_MAP_ROOT`, `/srv/bikes-map`), each named by the SHA-256 of its
rounded position, so no position is in a file's name or the logs.

Its Podcasts tab lists its owner's NRK favourites, then the shows pinned to it in its config's `podcasts`, each with
its newest episodes and the owner's NRK listening progress: **`GET /api/devices/podcasts`** (`StoredPodcasts`, as the
NRK provider stored it in `v1:podcasts:<device id>`; `{"fetched_at": null, "shows": []}` while there's none, or while
its podcasts are off), also getFeed's `podcasts` event. An episode is played from NRK's own address:
**`GET /api/devices/podcasts/<show>/episodes/<episode>`** (`PodcastPlayback`) reads NRK's playback manifest and the
owner's progress on it as it's asked, and **`PUT .../progress`** (`PodcastProgressReport`, `204`) passes the position
on to the owner's NRK account, as radio.nrk.no does, so the NRK app carries on from it. Both are a `409` while the
owner's account hasn't NRK linked, and a `502` when NRK fails; NRK's tokens never leave the broker.

The weather also carries the place's backgrounds so far (`background`, `v1:background:<key>`): one AI-made photo per part
of the day, each named by its SHA-256. The screen loads each as a plain image from **`GET /api/backgrounds/<digest>`**
(`broker/routes/backgrounds.py`), which takes no secret (an `<img>` can't send one) and is cached as immutable.

**Health reports.** A touchscreen kiosk pings every 15 minutes or so: **`POST /api/devices/health`**
(`KioskHealthReport`, `204`; an e-paper screen, which reports with its poll, is a `409`) carries:

- the version it runs;
- `status`: whether its player is ready and active, whether something plays, its screen, Tailscale and what is wrong
  now, if anything;
- `vitals`: its Raspberry Pi's temperature, power, uptime, free disk and memory, and Wi-Fi signal;
- `errors`: what its app and services logged as a warning or worse since the last report;
- when its last nightly update failed or was rolled back and it hasn't reported that yet, the failure with the update's
  journal lines.

A kiosk on a version from before `status`, `vitals` and `errors` sends none of the three. The route
(`broker/routes/kiosk_health.py`) publishes the latest status and vitals for Devi (see
[The tablets' latest states](#the-tablets-latest-states-for-devi)) and, like a screen's poll, forwards the rest in the
background (`broker/services/telemetry.py`). A failure of any of it never fails the report. What it forwards:

- to VictoriaMetrics, one line a report, `kiosk,device_id=<id>,version=<version> up=1i,...`. vmui's `kiosk_up` is always
  there, so its last sample is when the kiosk was last seen. Then come the vitals the kiosk could read (`kiosk_cpu_temp_c`,
  `kiosk_throttled`, `kiosk_under_voltage`, `kiosk_uptime_s`, `kiosk_disk_free_mb`, `kiosk_memory_available_mb`,
  `kiosk_wifi_rssi_dbm`) and, with a status, these as 0 or 1: `kiosk_player_ready`, `kiosk_player_active`,
  `kiosk_spotify_signed_in`, `kiosk_screen_awake` (a dimmed one isn't), `kiosk_tailscale_joined`, `kiosk_has_problem`;
- to VictoriaLogs, as `service=countdown-kiosk`, `host=<device id>`:
  - each of `errors`, at its own level and time, with its systemd `unit`;
  - when what is wrong isn't what the last report said, a line with the new problem (`warn`), or that the last one
    cleared (`info`). The last ones are in the broker's memory, so a problem is logged again after a restart;
  - with a failed update, an `info` line saying which version failed and how, then each of the update's journal lines;
    these carry the failed `version` and the `update_result` (`failed` or `rolled_back`).

**Update channels.** Every touchscreen is on an update channel, `stable` or `beta` (`devices.update_channel`), which
its config answers as `update_channel` for its updater: every touchscreen starts on `stable`. It's read-only there:
neither a whole save (`PUT /api/devices/config`, which may send it back as it came, whatever it says) nor a section's
changes it. Only an admin moves one, on the settings site (`broker/routes/admin.py`): **`GET /api/admin/devices`**
(`AdminDevices`) lists every touchscreen, a touchscreen that registered itself and no one has paired too, with its name,
whether it's paired, when it was last seen and its channel; **`PUT /api/admin/devices/<device_id>/update-channel`**
(`UpdateChannelChange`, answering the `AdminTouchscreen`; `404` for no such device, `409` for an e-paper screen) moves
one. **`/admin`** is the page that does both, a stable/beta switch for each touchscreen. Admins are the members of
the Pocket ID group `ADMIN_GROUP` names (`admins`, the group the log, metric and database viewers are for), as the
login's `Remote-Groups` header says: without a login these are a `401`, for anyone else signed in a `403`, and with
no `ADMIN_GROUP` set no one is an admin.

## Pairing and settings

Every browser page needs a Pocket ID login as a member of the group `countdown`. The reverse proxy forward-auths the request to
Tinyauth, which sets the `Remote-*` headers (`Remote-User`, `Remote-Email`, `Remote-Name`, `Remote-Groups`, `Remote-Sub`)
that the broker trusts (so it is reachable only from the `edge` network, and the reverse proxy strips those headers from every
incoming request). Only the Spotify sign-in's pages (`/spotify/sign-in`, let in by the code in its link), `/about` and
the device endpoints are public. There is no sign-up: an admin makes each account in Pocket ID beforehand
([The edge](#the-edge)).

- **By token (the normal way).** After Wi-Fi setup the screen sends its owner's browser to `/pair?t=<token>` (or
  `/pair#<token>`), where the token is `sha256("pairing:" + sha256hex(secret))`. The page waits, polling
  `POST /pair/token`, until the screen has registered (giving up after 90 seconds), then pairs it and opens its
  settings. Someone else's device is a `409`.
- **By code (a fallback).** `flask devices code <device_id>` issues a 6-character code, valid 10 minutes, which the
  owner enters at `/pair`. The render pool draws it on the screen if the screen has been paired before (it only draws
  named screens); for a new screen, read it from the command's output. A code can also hand a device to a new owner.
  Wrong codes are throttled per IP.
- **A touchscreen, through the login.** The tablet opens
  `https://<APP_HOST>/register?secret_hash=<sha256hex(secret)>&width=<px>&height=<px>`. The login signs the person in,
  and the same request then registers the touchscreen and makes them its owner in one transaction, with no code. Only
  the secret's hash is sent. A visit that the browser says came from another site (`Sec-Fetch-Site`) gets a confirm button instead, so a link elsewhere can't add a device to a
  signed-in person's account. Someone else's touchscreen is a `409`. With `&return_to=<url>` the page redirects back
  to the tablet's app instead, adding `device_id=<id>` (or `error=taken`). The URL's origin must be listed in the
  setting `TOUCHSCREEN_RETURN_ORIGINS`, or the request is refused before anything is registered.
  The same origins may call the touchscreen's routes on `API_HOST` from the browser (CORS): `/api/devices/*`,
  `/api/stops/search`, `/api/stops/near`, `/api/places/search`, `/api/places/here`, `/api/postcodes/lookup` and
  `/api/postcodes/near` (broker/cors.py).

A kiosk's setup finds where it is (`broker/routes/location.py`): `POST /api/postcodes/near` takes a position the
owner's phone found for itself and answers the 10 UK postcodes nearest it, from postcodes.io.
`GET /api/postcodes/lookup?postcode=` places a postcode the owner types (postcodes.io for the UK's, Kartverket for
Norway's), and `GET /api/stops/near?latitude=&longitude=` lists the Tube stations (within 1.5 km) and bus stops (within
500 m) near it, from TfL. Each needs a paired device's secret (or, for the postcodes near a position, its owner's
login); none logs a position or a postcode.

A new touchscreen's setup runs on its owner's phone in the **phone wizard**, which is the-max-mix's, not the
broker's: each release of the-max-mix publishes the wizard as a static site (`wizard-<tag>.tar.gz` on the release),
and the phone gets the one of the version the touchscreen runs, so the two always match. The touchscreen's QR code is
`/pair/add?v=<version>#<token>`; pairing keeps the version's release tag (`devices.wizard_tag`), and
`/device/<id>/setup`, the one address the setup always comes back to, sends the phone on to `/wizard/<tag>/?device=<id>`.
The reverse proxy serves `/wizard/` itself, behind the login, from a volume the broker unpacks the bundles in
(`broker/services/wizard_bundles.py`). The first phone to need a tag has the broker download its bundle from GitHub,
check its build attestation (it was built by the-max-mix's own release workflow: `broker/clients/attestations.py`, with
no token) and unpack it; meanwhile the phone sees a page that waits, and says so if that failed, with a button to try
again. An unverified bundle is never unpacked, and no other version's wizard stands in. A touchscreen whose code says
no version a release has is asked to be updated and scanned again.

The broker's own pages in that setup look like the setup the touchscreen is showing, not like the rest of the site
(`templates/touchscreen_base.html`, `static/touchscreen_setup.css`): `/pair/add?t=` when the token is a registered
touchscreen's, the wait at `/device/<id>/setup`, `/spotify/sign-in`, `/device/<id>/soloist-key` and `/pair/done`. The
pairing page is the site's own for anything else (an e-paper screen's token, one no screen has registered with yet, a
code).

The touchscreen reports on its own setup, so that the wizard and its own screen show the same step
(`services/touchscreen_setup.py`). It reports with `PUT /api/devices/setup`, first as soon as it has registered, with
the PKCE challenge of its first person's Spotify sign-in, and later that it has exchanged that sign-in's code (which
ends the Spotify step), that its Soloist has signed in, that its phone is paired over Bluetooth, and that it has
finished. The Soloist key step is the touchscreen having its key, so one that already has one skips it. The broker
works the step out from those and from what it knows itself, and answers it to both at `GET /api/devices/setup` (the
phone with its owner's login and `?device_id=`). The touchscreen still exchanges Spotify's code itself, with a verifier
that never leaves it.

The wizard acts through its API, `/device/<id>/setup/api/...` (`broker/routes/setup_api.py`): JSON, with the owner's
login, for a touchscreen of theirs, and only from this site's own pages. What each call takes and answers is the store
contract's, which the-max-mix's wizard is written against too: countdown-api's `store.yaml` (the paths under
`/device/{device_id}/setup/`, which include the waiting page's `setup/wizard`, and the `Setup…` schemas), with an
example of each in its fixture `setup_wizard.json`. The routes are declared with the contract's models, and their tests
check the answers against those examples, so the bodies are described there and not here. What the calls are for: `spotify`
answers where to sign in (a sign-in made from the reported challenge); `soloist-key` saves the touchscreen's one key,
over any it had, during the setup or after it; and `location/...` is where the touchscreen is. There the
phone posts the position its browser found (`near`) for the UK postcodes nearest, or in the US the ZIP code it is in
and then the nearest, never an office building's; or the owner types a UK or Norwegian postcode, or a US ZIP code
(`postcode`), which answers where it is and the Tube stations and bus stops near it, or in New York its subway
stations, or in Los Angeles LA Metro's rail stations and bus stops. Those answers are the data as the kiosk's own
routes answer it (`POST /api/postcodes/near`, `GET /api/postcodes/lookup`, `GET /api/stops/near`); drawing it (a
line's colours, a distance, whether a postcode is called a ZIP code) is the wizard's. The save (`save`) sets the
touchscreen's notice board (the postcode), its weather (the town at the postcode's position) and its arrivals (the
stops picked), and ends the step; `skip` ends it with nothing saved. A position is posted, never part of an address,
and neither it nor a postcode is logged.

Pairing gives the screen its internal name (its slug, which is its device id), puts it on the render pool's list and
queues its first render. Its owner can give it a friendly name on its settings page.

A screen paired for the first time starts with the settings its owner saved for new screens of its type, if they saved
any: "Use this screen's settings" in the Screen section of a screen's page keeps that screen's settings, as last
saved, for new e-paper screens or new touchscreens (one set for each, `screen_defaults`). They are how the screen
looks and what it shows (`services/screen_defaults.py`), never its size, frame format or whether it can set its
brightness. Saving them again replaces them, and "Stop using them" goes back to the standard settings.

Each screen's settings are at `/device/<id>` (and `/device` for the most recently paired one): departure stops (TfL and
Entur), the weather place (an Open-Meteo search), a postcode for the notice board (and the household's address for its
bin collection days, cleared when the postcode changes: in Norway saved only when Kartverket's address register has
exactly one match in the postcode, and anywhere else as the owner types it, with its town, saved only when Binable has
a bin collection day for it), per-screen integration visibility,
language, style, clock format and name, and on an HD screen (1872x1404) how the weather is drawn. Connections and
credentials for music, GitHub, Parcel and Energy live at `/account`, shared across screens; blank replacement
secret fields keep the saved credentials. Binable (https://binable.app, `broker/clients/binable.py`) is asked about an
address outside Norway once, as it's saved, with `BINABLE_API_KEY`: the key countdown's bins provider asks it for the
collection days with. Unset, it is asked without one, at its anonymous limit of a handful of requests, after which an
address can't be checked for a while. The Parcel API key also has a page of its own, `/account/parcel` (the
contract's `connectParcelPage`): where to find the key, a box with a Paste button, and nothing else of the account. A
touchscreen whose owner's account has no key shows a code that opens it on a phone. NRK is linked at `/account/nrk`
(the contract's `connectNrkPage`): NRK has no sign-in for other apps, and its own asks a Cloudflare Turnstile check only
its page can pass, so the page takes radio.nrk.no's session cookies (a `Cookie` header, cookie table rows, or a JSON or cookies.txt export, pasted or uploaded) copied from a browser signed in there.
The broker checks it by swapping it for a token (`broker/clients/nrk.py`) and keeps NRK's session (the cookie, the access
token and its expiry, and the person's NRK id), encrypted, renewing the token with the cookie before it expires. A
session NRK refuses to renew is unlinked until the owner pastes a new cookie.
A touchscreen's page has a Podcasts section: whether its tab shows, and the shows pinned to it, picked from NRK's
search.

Style has a large selected preview and a browsable strip of alternatives; Layout separately chooses the panel
arrangement. Both use native radio choices (arrow keys to select), with scroll buttons when previews do not fit.
The header thumbnail uses the screen's latest real frame, or an empty state before its first render.
`/device/<id>/screen` shows the screen's current frame. "Unlink screen" revokes the screen's
secret; a replacement screen can't yet join an existing device, so it registers as a new one.

Until a weather place is picked, the page suggests the biggest town near the visitor's IP, looked up locally in DB-IP's
[IP to City Lite](https://db-ip.com/db/download/ip-to-city-lite) and [GeoNames](https://www.geonames.org) (both CC BY
4.0), which `scripts/fetch_geodata.py` downloads into the image when it's built. It also downloads the US Census's ZIP
Code Tabulation Areas and their boundaries (the ZIP code a phone in the US is in and those near it, and each one's
county and, from its centre, its time zone: the screen's clock, quiet hours and parcel and Glowmarkt days, looked up
offline with [tzfpy](https://github.com/ringsaturn/tzfpy) in
[timezone-boundary-builder](https://github.com/evansiroky/timezone-boundary-builder)'s zones, ODbL; a ZIP code it can't
place keeps New York's), MTA's static subway GTFS (New
York's stations and their lines, for the stop search and a setup's stops) and LA Metro's static rail and bus GTFS (Los
Angeles's rail stations and bus stops, each bus stop with its lines and the way its buses go, kept to about 650 kB; Metro
is credited as the data's source where its stops are shown).

When a device changes hands (`unpair`, `forget`, or paired by someone else) or an account is removed from its settings,
the providers' data for it is deleted from Redis too (`broker/services/device_keys.py`), and in the first case a
touchscreen's latest state is removed from Mosquitto.

## What's in Redis

SQLite is the source of truth; Redis holds what countdown reads. The broker writes:

- `v1:sub:<source>`: what the providers should fetch (stops, weather places, postcodes, household addresses, devices,
  and the bike-share positions of the paired touchscreens with it on, each rounded to 4 decimal places), then
  publishes
  `v1:sub:changed`;
- `v1:background-place:<weather key>`: for each member of `v1:sub:background` (the places the paired touchscreens
  show), its name, country and the postcodes of their notice boards, written in the subscriptions' transaction and
  deleted when the place leaves the set;
- `v1:config:<device id>`: each paired screen's config (no credentials in it);
- `v1:pairing:<device id>`: the config with the live pairing code, for its 10 minutes;
- `v1:render:screens`: the screens the pool draws (device id to slug), leaving out any not seen for 24 hours;
- render jobs on `v1:render:jobs`, for each screen whose config changed.

The subscriptions are rewritten in full on every config save, when the broker starts and by `flask config publish`.
The configs and the screen list are rewritten then too, and also every minute, writing only what differs. A failed
write is logged and the save still succeeds. The providers
write their data with a TTL, and the broker reads each screen's frame (`v1:frame:<device id>`) and pace hints
(`v1:pace:<source>:<id>`) from the pool and providers.

Every key, its value and TTL is in the store contract, [countdown-api](https://github.com/nvor-labs/countdown-api), used
here as the `vendor/countdown-api` submodule. Its fixtures are what both sides' tests read
(`tests/test_store_contract.py`). To change a stored shape, change countdown-api first, then bump the submodule here
(`git -C vendor/countdown-api checkout <commit>`, `uv lock`). Add fields rather than change them: older readers ignore
fields they don't know.

## The tablets' latest states, for Devi

[Devi](https://github.com/nvor-labs/devi) shows the touchscreens live, from what the broker publishes over MQTT to
Mosquitto where the setting `MQTT` is on (see [Mosquitto](#mosquitto)). The layout is between this server and Devi, so
it isn't in the store contract: it's defined in `broker/services/device_status.py`. Change it in both together.

**Topic `v1/devices/<device id>/status`**, for each paired touchscreen that has reported its health, by its device id
(12 hex digits). MQTT 5, QoS 1 and retained, so a new subscriber gets each tablet's last at once. The payload is a JSON
object, always with all five keys:

| Key | Value |
|---|---|
| `received_at` | When the broker took the report, by its own clock: ISO 8601, UTC. |
| `name` | What its owner calls it (`device_name`); `null` if they haven't said, or it's blank. |
| `version` | The version it runs. |
| `status` | The report's `KioskStatus` object, or `null` if it sent none. |
| `vitals` | The report's `KioskVitals` object, or `null` if it sent none. |

Each report replaces its tablet's message. **An empty message means the tablet was removed:** it was unpaired, got
another owner or was forgotten. Each message lapses after 30 days, in case a removal never reached Mosquitto.

Publishing never holds up a report or an unpairing (`broker/clients/mqtt.py`). One connection, which comes back by
itself, sends in the background; while Mosquitto is down, the last message of each tablet waits in the broker's memory.
A `flask devices` command that removes a tablet waits up to 5 seconds for Mosquitto as it ends, and says so if it
couldn't be reached.

## The hosts' containers, for Devi

Where `MQTT=true`, Telegraf (the service `telegraf`) reads every container on the host through the socket proxy, not
only countdown's: on dev's host that includes home-stack's and Devi's. Each minute it publishes each
container's state and health to Mosquitto, as the user `telegraf`.

**Topic `v1/hosts/<host>/containers/<container name>`**, where `<host>` is the Docker host's own name. MQTT 5, QoS 1
and retained, so Devi gets every container at once when it subscribes. Each message lapses after five minutes, so a
removed container drops out on its own. The payload is Telegraf's JSON batch, `{"metrics": [...]}`, with two metrics:

- `docker_container_status`: the tag `container_status` (`running`, `exited`, ...) and the fields `exitcode`,
  `oomkilled`, `started_at`, `finished_at` and `uptime_ns`, among others.
- `docker_container_health`: only for a container with a healthcheck, the field `health_status` (`healthy`,
  `unhealthy`, `starting`) and `failing_streak`.

Of a container's labels, only `com.docker.compose.project` and `com.docker.compose.service` become tags, and none of
its environment: another project's labels can hold its secrets. The config is in the service's entrypoint in
`docker-compose.yml`, which writes it to a tmpfs at start, as the container is read-only.

## Other endpoints

- **`/apidoc`** lists every route the broker serves, with its methods, path parameters and its view's docstring, as
  [SpecTree](https://github.com/0b01001001/spectree) builds it from the registered blueprints: `/apidoc/swagger/`,
  `/apidoc/redoc/` or `/apidoc/scalar/`, and the OpenAPI document at `/apidoc/openapi.json`. It's on the settings site,
  for anyone signed in (also on `scripts/dev_server.py`'s). A JSON route declares its request and response schemas
  with `@spec.validate`, which enforces them: see `broker/api_docs.py`. The routes shared with other repositories are
  specified in countdown-api's `store.yaml` as well. On the host,
  `docker exec countdown-server flask --app wsgi routes` lists the same routes in a terminal.
- **`GET /about`** is a public page about the display (no login), with pictures in `broker/static/display/`.
- **`/internal/providers/*`** is the providers' own API (`broker/routes/internal/`, a module per provider). They call
  it with `Authorization: Bearer <INTERNAL_API_TOKEN>` (`broker/providers/internal_client.py`) at `BROKER_INTERNAL_URL`,
  `http://countdown-server:5001`, the bikes map's over the compose network and countdown's over `countdown_internal`.
  That's the broker's internal port: gunicorn's second listener, which isn't published. It answers 404 for any path outside `/internal`, so the login's `Remote-*`
  headers, which nothing strips on that way in, open nothing (`OnlyInternalOnItsPort` in `broker/internal_auth.py`).

  The reverse proxy never sends `/internal/*` to the broker, the broker sends no CORS headers on it and nothing in it is cached
  (`no-store`). Without `INTERNAL_API_TOKEN` it answers 503.
- **`GET /api/status/devices`** lists every device's `device_name`, `created_at`, `paired_at` and `last_seen_at`, for a
  Home Assistant REST sensor. It needs `Authorization: Bearer <STATUS_TOKEN>`, and is a 404 while `STATUS_TOKEN` is
  unset.

```yaml
rest:
  - resource: https://api.countdown.run/api/status/devices
    headers:
      Authorization: !secret countdown_server_status_token   # "Bearer <STATUS_TOKEN>"
    scan_interval: 300
    sensor:
      - name: Countdown last seen
        value_template: "{{ value_json['<device id>'].last_seen_at }}"
        device_class: timestamp
```

## Development

Python 3.15 and [uv](https://docs.astral.sh/uv/). Clone with the submodule:

```bash
git clone --recurse-submodules https://github.com/nvor-labs/countdown-server.git   # or: git submodule update --init
uv sync && source .venv/bin/activate
cp .env.example .env   # fill in Spotify app credentials, FLASK_SECRET_KEY and CREDENTIAL_ENCRYPTION_KEY
export SPOTIFY_REDIRECT_URI=https://app.countdown.run/auth/spotify/callback
export $(grep -v '^#' .env | xargs)
FLASK_DEBUG=1 python wsgi.py
```

The broker uses Redis at `REDIS_URL` (default `redis://127.0.0.1:6379/0`) with `REDIS_PASSWORD`. There's no login proxy
locally, so send the `Remote-*` headers yourself (e.g. with a header extension). To play a screen without hardware:

```bash
python scripts/simulate_device.py            # registers, and prints how to issue a pairing code
python scripts/simulate_device.py --token    # prints the /pair URL instead
# --secret <random string> to be the same screen across runs; pass a base URL to use the deployed broker
```

To try the settings site without Redis, the login or a screen, `uv run python scripts/dev_server.py` starts it on a
fresh database with an in-memory Redis, signed in as a user with an e-paper screen, an HD one and a touchscreen.

**Tests, lint and types** (CI runs the tests and the lint on every PR, the tests split into 3 shards with coverage to
Codecov; the type check, the browser tests and each image's build run on a PR only when it changes something they read,
which `tests.yml`'s `changes` job lists, and always on main):

```bash
uv run python -m pytest --cov=broker
npm ci && uv run pre-commit run --all-files   # every lint the commit hook runs (Ruff, Biome, shellcheck, zizmor, ...) and ty
uv run deptry .
```

`uv run pre-commit install` runs the same checks on each commit, for the files it changes.

External APIs are mocked and Redis is fakeredis, which runs no Lua: there the render queue's script is a stand-in in
Python (`tests/fake_store.py`). The script itself is tested against a real `redis-server` when one is installed (CI
has one; `brew install redis` locally), and the stand-in by the same tests. What reaches Devi is tested on a real
Mosquitto, `docker-compose.yml`'s own service, where there's Docker (`tests/test_mosquitto.py`).
`node --test tests/browser/*.test.cjs` tests the pages' JavaScript.

**Browser tests.** `npm run test:e2e` opens the broker's own pages in a touchscreen's setup on its owner's phone (the
pairing page, the wait for the phone wizard, Spotify's answer, a Soloist key it already has) in a real
browser, at two phone sizes (`e2e/`, with Playwright; CI runs them as the Tests workflow's `e2e` job). Playwright
starts the broker itself, on a fresh database with nothing outside reached (`scripts/e2e_server.py`, where the phone
wizard is a one-page stand-in), and each test plays its own touchscreen over the device API. `e2e/states.ts` lists every state of those pages, and each is checked
for its layout (`e2e/layout.ts`: nothing off centre, overlapping, wider than the phone or showing while hidden) and
with axe for accessibility; the other specs tap through the pages as their scripts run. Locally they need Playwright's Chromium once:
`npx playwright install chromium`. A failed run's report is in `e2e/playwright-report/` (`npx playwright show-report
e2e/playwright-report`), and CI uploads it as the run's `e2e-report` artifact.

**Schema changes.** Edit `broker/models.py`, then generate a migration and read it before committing (autogenerate
misses renames and never backfills data):

```bash
flask --app wsgi db migrate -m "add nickname to devices"
```

The app runs pending migrations on startup, so deploying is all a migration needs.
`test_migrations_match_the_models` fails if a model changes without one.

**Code layout:** `broker/routes/` (Flask blueprints), `broker/services/` (the broker's own logic), `broker/clients/`
(outside APIs), `broker/models.py` and `broker/migrations/` (the schema), `broker/cli.py` (admin commands), and the
bikes map provider in `broker/providers/bikes_map.py`, which runs on the loop in `broker/providers/loop.py`. `tests/`
mirrors it.

## Admin commands

Run on the host with `docker exec countdown-server flask --app wsgi <command>`:

| Command | Does |
|---|---|
| `devices list` | List every device. |
| `devices code <device_id>` | Issue a pairing code (drawn on the screen if it has been paired before). |
| `devices owner <device_id> <user id>` | Pair a device with a user. |
| `devices unpair <device_id> [--config]` | Clear its owner and show a new code; `--config` also resets its settings and linked accounts. |
| `devices forget <device_id>` | Delete it; the screen registers again as a new device. On any deployment but prod, the screen's settings page has a **Forget this screen** button that does the same. |
| `devices seed-touchscreen <user id> [--width W] [--height H]` | Add a test touchscreen paired with a user (dev only), and print its secret. |
| `config publish` | Rewrite the configs and subscriptions in Redis. |
| `backgrounds refresh [weather_key]` | Have a place's weather backgrounds made again (every subscribed place's if none is given; each new picture is paid for). |

Each change to a device's pairing also updates its config in Redis and queues a render.

## Deploying

Run the **Release** workflow from the Actions tab on `main`, picking `patch`, `minor` or `major` (or push a `v*` tag).
It builds one image, `ghcr.io/nvor-labs/countdown-server` (the broker and the bikes map provider), on a runner of each
architecture (arm64 for the production host, amd64 for dev's home server), and joins the two under one tag, the release
and `latest`. Everything else that runs is upstream's image, pinned in `docker-compose.yml` or in
[cluster](https://github.com/nvor-labs/cluster), which also has the config of Fluent Bit and VictoriaMetrics (the vmui
dashboards among it).

It also creates the GitHub Release for the tag, with generated notes. A release deploys to **dev** with no approval: starting the release is the
decision. Production is never touched by a release; it gets a tag that has been through dev, by promotion (below), on
a k3s cluster of its own. Dev's deploy is `deploy-compose.yml`, which fetches the secrets from OpenBao (see Secrets) and
deploys through the host's Docker daemon (below): every service, one job. It is no longer how production is deployed
(see [Promoting to production](#promoting-to-production)). The services are the broker and the bikes map provider,
VictoriaLogs, VictoriaMetrics, Redis, the Docker socket proxy, Tinyauth and Pocket ID, at the versions pinned in
`docker-compose.yml`; on dev, most of them are the cluster's (below). A deploy backs up Pocket ID's
data (see [Backups](#backups)) first, waits until the containers run and are healthy (the broker answering with its database
migrated), and then removes the older tags of this repository's images, keeping the one
it deployed and the newest other (to roll back to); upstream's images and countdown's are left alone. The broker backs up
its own database, when a start has a migration to run (see [Backups](#backups)).

### Dev on the cluster

On dev, the broker, the bikes map provider, Redis, its viewer, VictoriaLogs, VictoriaMetrics, Mosquitto, Tinyauth
and Pocket ID run on the home server's k3s cluster (`IN_CLUSTER=true`), from
[cluster](https://github.com/nvor-labs/cluster)'s `countdown/`, on the same data directories (Mosquitto and Tinyauth keep
their own). A change here to how one of them runs (its settings, secrets, volumes or ports, or Tinyauth's access rules)
has to be made there too. A release moves the version of this repository's images there with a pull request, which is
yours to merge and for which `COUNTDOWN_API_BUMP_TOKEN` has to reach that repository too.

The addresses are the cluster's too, in its `countdown/ingress.yaml`, so a route or access rule in the labels here has to be
made there as well.

The rest stays in Compose: Telegraf, which reports on the host's containers, and Mosquitto's way in from the
tailnet. `docker-compose.cluster.yml` puts a small forwarder in the place of VictoriaLogs, VictoriaMetrics and
Mosquitto, which reaches the cluster at 172.17.0.1, the host's address on Docker's network. The host's logs and metrics
are collected by the cluster's log collector (cluster's `logs/`), which reads Docker's log files too.

**Never run a broker in Compose on dev while the cluster runs one:** two with the database open can corrupt it. A deploy of a
release from before the move is refused. Pocket ID guards its own data: a second one stops at
once.

### Promoting to production

Production runs on a k3s cluster of its own, on the Oracle Cloud host, from
[cluster](https://github.com/nvor-labs/cluster)'s `prod/`, as dev runs from its `countdown/`: `prod/countdown/` is dev's
manifests with production's differences, and its `kustomization.yaml` has the versions that run. A change to how a
service runs (its settings, secrets, volumes or ports, or Tinyauth's access rules) has to be made there.

Run the **Promote** workflow from the Actions tab on `main` with the release's tag (`v1.2.3`). It builds nothing and
deploys nothing itself: it opens a pull request in cluster that moves production's versions of this repository's images
to that tag, the same tag that ran on dev. Its `check` job fails
before anyone is asked if:

- the tag doesn't exist or its commit isn't on `main`;
- the tag wasn't deployed to dev: a deployment to `dev` recorded on the tag's commit has to have succeeded. (A
  Release started with the button runs on `main`, so its deployments carry the tag's commit rather than the tag,
  which is why they are looked up by commit.) The one other way through is a tag that was promoted before, which
  is a rollback.

Then the `approve-prod` environment's reviewers are asked once for the whole promotion, and the `deploy (prod)` job
opens the pull request, "Move countdown-server to v1.2.3 on prod", for which `COUNTDOWN_API_BUMP_TOKEN` has to reach
that repository, as for dev. It is on a branch of its own (`bump/countdown-server-prod`), so it never takes over the one
a release opened for dev, and a later promotion takes over one that is still waiting. The pull request is yours to
merge, and merging it is the deploy: Argo CD on production's cluster rolls it out. Until then nothing on production
changes. Unlike a Compose deploy, a promotion takes no copy of Pocket ID's data first (see [Backups](#backups)). One
promotion runs at a time.

To **roll back production,** promote an older tag that was deployed to dev or promoted before, and merge its pull
request; the same checks and approval apply. Reverting the pull request that moved the versions, in cluster, does the
same without a promotion. If a release since that tag changed the database's schema, restore the copy from before it first (see
[Backups](#backups)): the older broker refuses to start on the newer database. To roll back dev, release a revert, or run
**Deploy compose** by hand with an older tag. Make compose changes in the repo: each deploy replaces what runs on the host.

The Compose files (`docker-compose.yml`, `config/prod.env`) and **Deploy compose** are no longer how production is
deployed, and can no longer put it back on Docker as it was: the reverse proxy production ran there, Caddy, and its
image are gone from this repository, so a Compose deploy there would start the services with nothing in front of them.
Run by hand with `prod`, Deploy compose still only plans.

**Deploying through the host's Docker daemon.** `deploy-compose.yml` (a release's `deploy (dev)` job, or Actions >
Deploy compose > Run workflow with a release tag) deploys that release to dev without running anything on the host. Run by
hand with `prod` it only plans: it pulls the images and prints what a deploy would do (which containers it would
replace and which it would leave alone), changing no container and taking no backup. It fetches the secrets from OpenBao
onto the runner, stages the compose file, settings and `.env` in `/opt/countdown-server` there (a fixed path, so
Compose's config hashes, and with them the services pinned upstream (Redis, Tinyauth, Pocket ID), don't change between
deploys; nothing on the host is read through it), and `scripts/deploy-context.sh` runs `docker compose` against the host
with `DOCKER_HOST=ssh://...`, over one shared SSH connection. One job deploys all the services, so there are no locks. It
recreates the services that run the release's image and leaves alone what is upstream's and unchanged.
Nothing is installed on the host but Docker.

**One-time setup** in the repository's settings:

- **Environments:**
  - `dev` and `prod`, with no reviewers: each only holds its host's secrets. Restrict `prod` to
    `main` and `v*` tags (deployment branches and tags), so no other branch's workflow can reach production's host.
  - `approve-prod` with yourself as a required reviewer: it is the one gate of a promotion. (A job can name only
    one environment, and a matrix of jobs that named a protected one would ask for approval each, which is why the
    approval is not `prod` itself.)
  - `terraform` and `terraform-prod`, each with yourself as a required reviewer (that's what stops the DNS
    records in `infra/cloudflare` applying on their own: a release or a promotion doesn't touch them) and a branch rule: see
    [infra/cloudflare/README.md](infra/cloudflare/README.md).
- **Secrets,** in each of `dev` and `prod` (an environment's secret takes precedence over a repository's of
  the same name, so a repository-level copy is only a fallback, and best deleted once every target has its own):
  `DEPLOY_HOST`, `DEPLOY_USER` (in the `docker` group, owning `/opt/countdown-server/`), `ORACLE_SSH_TOKEN` (a
  private key for that user) and `DEPLOY_SSH_KNOWN_HOSTS` (`ssh-keyscan <host>`), plus the DNS ones in
  [infra/cloudflare/README.md](infra/cloudflare/README.md#setup). Codecov needs no token: the tests upload coverage
  with the job's GitHub OIDC token.
  - **`dev` is the home server,** `nikolai-server` (`DEPLOY_HOST=nikolai-server.tail7c722e.ts.net`, `DEPLOY_USER=ansible`),
    reachable only over Tailscale. Its deploy jobs first join the tailnet as `tag:ci` (the `tailscale/github-action` step,
    skipped where the variable `TAILSCALE_CLIENT_ID` is empty, as in `prod`), so `dev` also needs the variables
    `TAILSCALE_CLIENT_ID` and `TAILSCALE_AUDIENCE`: a Tailscale federated identity (Settings > Trust credentials >
    OpenID Connect, issuer GitHub, subject `repo:nvor-labs/countdown-server:environment:dev`, scope `auth_keys` write with
    `tag:ci`). Neither is secret, and no Tailscale secret is stored anywhere. The tailnet's ACL must let `tag:ci` SSH to the server. The host's `/opt/countdown-server/` comes from [server-config](https://github.com/nvor-labs/server-config).
    Dev's reverse proxy is the cluster's Traefik, which has a certificate for `*.countdown.build`. Its names (all in
    `countdown.build`) are CNAMEs to `home.vorkinn.org`.
- **The host** needs Docker Compose v2 (`sudo apt install docker-compose-v2`), and `curl`.
- **Before the first promotion,** OpenBao's `secret/countdown/prod/...` paths have to hold the production secrets (see
  Secrets below).

### Secrets

Every secret is in [OpenBao](https://openbao.vorkinn.org), as a key of a KV v2 secret under `secret/`, laid out by
domain rather than by repository: `countdown/dev/...` and `countdown/prod/...` for one environment's, `countdown/...`
for what both share (Spotify, TfL), and `infra/...` for what other projects share too. cloud-stack's
`openbao/mapping.tsv` is the layout, and which role reads each path. `secrets-map.json` says which `<path>#<key>` fills
which variable of which `.env` file (`broker.env`, `internal.env` (the token the
providers call the broker's internal API with), `redis.env`, `mqtt.env`, `mqtt-telegraf.env` and `mqtt-devi.env` (the
passwords of Mosquitto's three users) and, where this repo runs the login, `tinyauth.env` and `pocket-id.env`); `.env.example` lists the broker's for local development. Settings
that aren't secret are in `config/<environment>.env` and `docker-compose.yml`. The key the broker reads
users' groups in Pocket ID with is `POCKET_ID_API_KEY` (`broker.env`), beside `POCKET_ID_URL` (a setting).
`BINABLE_API_KEY` isn't in `secrets-map.json`: the broker gets it on the clusters, from the `binable` Secret
countdown's bins provider reads there (`countdown/binable` in OpenBao, which this repository's roles can't read), and
in Compose asks Binable without one.

On every deploy, `deploy-compose.yml` runs the shared action `nvorkinn/.github/actions/openbao-secrets`, which logs in
to OpenBao with the job's GitHub OIDC token as the role `countdown-server-dev` or `countdown-server-prod`. Each role is
bound to this repository and its GitHub environment, and reads only its own paths, so a dev job can't read production's
secrets. The action writes one `<name>.env` per file of `secrets-map.json`'s target, on the runner, where
`deploy-context.sh` stages them next to the compose file for Compose to read as the services' `env_file`s. No secrets
file is left on the host (the containers get the values as their environment). A deploy fails, before it changes
anything, if OpenBao can't be reached or a path or key is missing. So OpenBao has to be up to deploy (running services
don't need it). No GitHub secret is involved: the job only needs `id-token: write`.

To change a secret, write the new value to its path in OpenBao and deploy. To add one, add it to cloud-stack's
`openbao/mapping.tsv` with this repository's role as a reader, run its `configure.sh`, write the value, and add
`"<VARIABLE>": "<path>#<key>"` to `secrets-map.json` under the file it belongs in.

### Settings

What differs between environments and isn't secret is in `config/<environment>.env`: the names the labels route
(`APP_HOST` for the settings site, `API_HOST` for the screens' API, `TAUTH_HOST` for Tinyauth, `ID_HOST` for Pocket ID,
`LOGS_HOST`, `METRICS_HOST`, the bare `APEX_HOST`, which redirects to `APP_HOST`, and `LEGACY_HOST`, the `auth.` name the
settings site and the API shared before: it still answers the API for boards flashed then and redirects everything else
to `APP_HOST`), `POCKET_ID_URL`, whether the Docker network `edge` is this project's to create
(`EDGE_OWNED`), whether the broker runs on a cluster instead (`IN_CLUSTER`, see [Dev on the cluster](#dev-on-the-cluster)), whether it runs the database viewer (`DB_VIEWER`, at `DB_VIEWER_HOST`) and the Redis viewer (`REDIS_VIEWER`, at `REDIS_VIEWER_HOST`), whether it publishes the tablets' states for Devi (`MQTT`), and the Spotify redirect URI. `deploy-context.sh` stages the environment's file as `settings.env`
next to `docker-compose.yml`, where the services list it in their `env_file`, and copies it into `.env`, where
Compose fills the names into the labels. One image and one compose file serve every environment. Each name needs an
A record to its environment's edge before the reverse proxy can get a certificate for it (`infra/cloudflare`), and the Spotify redirect URI has to be registered in the
Spotify app. A test fails if the environments' files don't set the same things.

## Operations

### Backups

The `broker_data` volume (the SQLite database, bound to `/opt/countdown-server/data/` on the host) and the `pocket_id_data` volume
(every user and passkey) are the only state worth backing up. The database is in WAL mode, so `broker.db` by itself
can be missing the latest commits (they may still be in `broker.db-wal`): copy it with SQLite's backup API, or with the
broker stopped ([docs/database.md](docs/database.md#one-owner-in-wal-mode) has the command). The `countdown_wizard` and `countdown_bikes_map` volumes
are fetched and cut again whenever something in them is missing.

The broker copies its database to `data/broker.db.bak-<revision>` (SQLite's backup API) whenever it starts with a migration
to run, and not otherwise, so a release that changes the schema leaves the database as it was. That is the only copy: the
next migration replaces it, and a start that fails and is restarted keeps the copy from before the first try. It is
on the same disk, so it guards against a bad migration, not a lost one. To go back after one, redeploy the older tag with that
copy restored over `data/broker.db` (an older image can't read a newer schema): with the broker stopped, and
`broker.db-wal` and `broker.db-shm` deleted first, or the old WAL would be replayed onto the restored file. The copy is
a single file, not in WAL mode. To an image from before the database went to WAL, convert it back first
([docs/database.md](docs/database.md#going-back-to-the-rollback-journal)).

`deploy-context.sh` tars Pocket ID's volume into `/opt/countdown-server/backups/` before each
Compose deploy (the newest 5 are kept; a promotion to production's cluster takes none); copy that folder off the host, since one disk failure takes both. To restore, stop
`pocket-id` (on dev, by turning its Deployment's `replicas` to 0 in cluster), extract a tarball into the volume (`docker run --rm -v pocket_id_data:/data -v "$PWD/backups:/backup"
alpine sh -c 'tar -xzf /backup/<file> -C /data && chown -R 65532:65532 /data'`) and start it again: Pocket ID runs as
65532 and won't start on data it can't write, and older backups were taken with the files owned by 1000.

### Logs

The cluster's Fluent Bit ([cluster](https://github.com/nvor-labs/cluster)'s `logs/`) tails every container's log, the
cluster's and Docker's, and ships it to VictoriaLogs, which keeps a week. The broker posts the screens'
logs there itself (`service=countdown-esp32`, `host=<device id>`), and the kiosks' errors, problems and failed updates
(`service=countdown-kiosk`). Our own services write JSON lines with `level` and `_msg`; every record gets `service` (for
containers, the container name) and `host`. Browse at `https://logs.countdown.run/select/vmui` (Pocket ID group `admins`
only), e.g. `{service="countdown-server"}`.

### Metrics

VictoriaMetrics keeps a month of pushed metrics: the screens' and the kiosks' (`kiosk_up` and the rest of their health
reports), via the broker, and the render pool's OTLP metrics and the host's (via the cluster's Fluent Bit). Browse at `https://metrics.countdown.run/vmui/` (group
`admins` only). Its Dashboards tab shows the dashboards in [cluster](https://github.com/nvor-labs/cluster) (one,
**Screens**, per screen and for the render pool), where VictoriaMetrics runs; try a query in vmui before changing one.
The ingest paths on both hosts take `Authorization: Bearer <LOGS_INGEST_TOKEN>`.

### Database

On dev, [sqlite-web](https://github.com/coleifer/sqlite-web) shows the database at `https://db.countdown.build` (Pocket ID
group `admins` only): browse the tables, or run SQL in a table's Query tab. It only runs on the cluster, beside the broker
([cluster](https://github.com/nvor-labs/cluster)'s `countdown/server.yaml`). It shows a copy, up to a minute old, which the
broker makes every minute where `DB_VIEWER=true` (`broker/services/db_viewer.py`): the live database is in
WAL mode, which sqlite-web can't read on a read-only mount. It can't change anything, not even the copy: the volume is mounted read-only and sqlite-web opens the file with `mode=ro`,
so a write fails with "readonly database". The linked accounts' credentials are stored encrypted, so they show as ciphertext.
Production doesn't run it (`DB_VIEWER=false`, and there's no DNS record).

### Redis

Capped at 128 MB, evicting only keys with a TTL. After a restart, the configs and screen list come back within a
minute and the bikes map provider refetches on its own. countdown's providers need the subscriptions, which come back
on the next settings save or broker restart; run `flask config publish` to restore them at once.

```bash
docker exec -it redis sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli'
```

Where `REDIS_VIEWER=true` (dev/QA), [Redis Insight](https://redis.io/insight/) shows the store at
`https://redis.countdown.build` (Pocket ID group `admins` only), already connected as `countdown`: browse the keys and
streams (`v1:github:changes`), or run commands in its CLI or Workbench. Unlike the database viewer it can write, which a
cache can take. It keeps nothing between restarts and can't add other connections. Production doesn't run it
(`REDIS_VIEWER=false`, and there's no DNS record).

### Mosquitto

Where `MQTT=true` (dev and production), [Mosquitto](https://mosquitto.org/) keeps [the tablets' latest
states](#the-tablets-latest-states-for-devi) and [the host's containers](#the-hosts-containers-for-devi) for Devi.
It has three users: `countdown-server`, the broker, may only write the tablets' states, `telegraf` only the containers',
and `devi` may only read both. No one gets in without a password. Their passwords are in OpenBao, as the key
`password` of `countdown/<environment>/mqtt`, `countdown/<environment>/mqtt-telegraf` and
`countdown/<environment>/mqtt-devi`; Devi's has a path of its own as Devi's deploy reads it too. The messages are in the volume `mosquitto_data`, saved at each change, and need no
backup: each tablet's is back with its next report.

It answers at port 1883 of this host's Tailscale address and on no other:
`mqtt://devi:<password>@<the host's name on the tailnet>:1883`, without TLS, as Tailscale encrypts it. Devi runs on
dev's host too, in a compose project of its own, so it reaches dev's there without leaving the host, and
production's over the tailnet. `mosquitto-tailnet`, a small socat container, carries it there: it finds the address on the
interface `tailscale0` and waits for it, so there is no address to set. If the host's Tailscale address ever changes, it
turns unhealthy; `docker restart mosquitto-tailnet` finds the new one.

The rest of the tailnet can reach the port too, unless its access rules say otherwise. They should let nothing in but
Devi's host and the admin's own devices, and above all not the touchscreens (`tag:kiosk`). On dev's host Devi doesn't
need a rule, as its traffic never enters the tailnet; for production they have to let dev's host in.

An environment that turns this on needs, before the deploy that does:

1. Its host on the tailnet, so that `ip addr show tailscale0` there has an address. The host's own DNS doesn't matter
   here, so it can join with `--accept-dns=false`: `mosquitto-tailnet` looks up no names, and Docker answers for
   `mosquitto`.
2. The access rules above.
3. The port free there: `sudo ss -ltnp 'sport = :1883'` should list nothing on `0.0.0.0`, `*` or the Tailscale address.
   (Mosquitto itself isn't in the list, as its port isn't published.)
4. All three passwords in OpenBao, at paths that cloud-stack's `openbao/mapping.tsv` lets the environment's role read (see
   [Secrets](#secrets)), and in `secrets-map.json`.

Without the passwords the deploy fails before it changes anything. Without the tailnet or the port it fails on
`mosquitto-tailnet`'s healthcheck, with everything else up.

That healthcheck runs on the host, so it doesn't show whether another one gets through. After the deploy, ask from dev's
host, in a container, as Devi is. Each of these should say `Connection Refused: not authorised`:

```bash
image=docker.io/library/eclipse-mosquitto:2.1.4-alpine
docker run --rm $image mosquitto_pub -h "$(tailscale ip -4)" -t health -n                 # dev's
docker run --rm $image mosquitto_pub -h "$(tailscale ip -4 countdown-prod)" -t health -n  # production's
```

If one hangs or says there's no route, look at the firewall of the host it asks. One that rejects by default, as Oracle
Cloud's images have, doesn't block the port by itself: Tailscale puts its own rules first, and they accept all that comes
in on `tailscale0` (what may come is the access rules' to say). But they are gone after something reloads the firewall
(`netfilter-persistent reload`, say), until `tailscaled` restarts, and were never there if it runs with
`--netfilter-mode=off`. This should print `-A INPUT -j ts-input` before any `REJECT` or `DROP`, then
`-A ts-input -i tailscale0 -j ACCEPT`:

```bash
sudo iptables -S INPUT; sudo iptables -S ts-input
```

The port needs no opening in Oracle Cloud's own network rules, and shouldn't have one.

### The edge

Each environment has one reverse proxy, one Tinyauth and one Pocket ID, all three on its cluster, where the reverse
proxy is Traefik. In the Compose setup, every countdown service joins the Docker network `edge`, and its `caddy*` labels
are its routes as Caddyfile: [caddy-docker-proxy](https://github.com/lucaslorentz/caddy-docker-proxy), which production
ran in Docker, built its Caddyfile from the labels of the containers on that network. This repository no longer builds
or runs it, so nothing reads those labels now: they stay as the record of the routes, which the tests check against the
broker's, and the cluster's routes have to match them. Where each runs:

- **Production** has all three on its own cluster, from [cluster](https://github.com/nvor-labs/cluster)'s
  `prod/countdown/`, which is dev's (below) with production's differences. `EDGE_OWNED=true` there only says that a
  Compose deploy would create the Docker network `edge` itself. In Compose, Tinyauth reads its apps' labels through a
  [socket proxy](https://github.com/Tecnativa/docker-socket-proxy) that allows read-only endpoints only; nothing else
  mounts the Docker socket.
- **Dev** has all three on the home server's cluster (`EDGE_OWNED=false`: Compose joins the host's `edge` network): the routes are in
  [cluster](https://github.com/nvor-labs/cluster)'s `countdown/ingress.yaml`, and Tinyauth's rules in `countdown/login.yaml`.

Tinyauth defines the snippet once, in its own labels (`caddy_0: (tinyauth)`), and a protected route adds
`import tinyauth`. Its only provider is Pocket ID (auto-redirect, no local users), and every protected app's
`tinyauth.apps.<app>.oauth.groups` label names the Pocket ID group allowed in: `countdown` for the settings site,
`admins` for the Victoria UIs. VictoriaLogs and VictoriaMetrics ingest (`/insert/*`, the metrics write paths) stays on
its bearer-token route with no login. Tinyauth 5.1 refused every OAuth user of an app restricted only by groups
([tinyauth#1016](https://github.com/steveiliop56/tinyauth/issues/1016)); the pinned 5.2.0 may have fixed it, but the
OAuth whitelist `/.*/` is still set globally and on each app, so the group is the only rule: **every protected app must
have a group label**, or any Pocket ID user can open it (a test checks).

**Hostnames are permanent.** Passkeys are bound to Pocket ID's hostname (`id.<domain>`, `ID_HOST`), so changing it
locks everyone out. Tinyauth is at `tauth.<domain>` (`TAUTH_HOST`).

**First start of an environment's Pocket ID** (it starts empty):

1. Open `https://id.<domain>/setup` and create the admin account with a passkey.
2. Create the groups `admins` and `countdown`; add yourself to both.
3. Create an OIDC client for Tinyauth with the callback URL `https://tauth.<domain>/api/oauth/callback/pocketid`; its id
   and secret go in OpenBao, at the `tinyauth.env` paths of `secrets-map.json`. Restart Tinyauth.
4. Create an API key (account settings > API keys > custom access: Users, read), which the broker reads users' groups
   with, for Podcasts on a touchscreen. It goes in OpenBao, at the `broker.env` path of `POCKET_ID_API_KEY`. Keys expire,
   so renew it in time.

**A new person** gets an account before their screen: add the user in Pocket ID, put them in the group `countdown` (and
in `podcasts`, if they may use Podcasts), and send them a login code from their page there. Pocket ID has them add a
passkey once they're in. Anyone who isn't signed in when they set a screen up is asked to sign in first.

`ENCRYPTION_KEY` (`pocket-id.env`) is generated once and never changed.

### Request tracing

Setting `LOG_REQUEST_HEADERS: "true"` in `docker-compose.yml` makes the broker log every
request's headers (never `Authorization` or cookies), for debugging sign-in redirects. Off by default.

## PR status check

One check, **Global PR Status**, is the only one branch protection needs to require. Other workflows only run when
their paths change, so requiring them directly would block every PR that doesn't touch them.

- [`create_global_pr_status.yml`](.github/workflows/create_global_pr_status.yml) opens the check, in progress, on the
  PR's head commit.
- [`all-checks.yml`](.github/workflows/all-checks.yml) runs whenever one of the workflows it lists finishes (a
  `workflow_run` trigger, so nothing polls). It finds the check by name and looks at every workflow run and check on the
  commit. While any is still running it does nothing, and the last one to finish runs it again. Once all have passed it
  approves the PR (`approve: true`) and then completes the check as `success`; if any failed, it completes it as
  `failure`. Approval skips drafts, forks and `github-actions[bot]`, and needs **Allow GitHub Actions to
  create and approve pull requests** enabled in the repository's settings.

Both call reusable workflows in [`nvorkinn/.github`](https://github.com/nvorkinn/.github), pinned to a commit; the
triggers and the list of workflows stay here. When you add a workflow that runs on pull requests, add its `name` to
`workflows:` in `all-checks.yml` (a test fails until you do), so its completion re-runs the gate. Fork PRs
get a read-only token that can't create the check, so they have no Global PR Status and aren't approved.
