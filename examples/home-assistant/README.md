# Home Assistant HTTP bridge

`dcagent-http-bridge` is a loopback HTTP/REST bridge to dcagent's Unix domain
socket. It runs on the same host as dcagent and listens on 127.0.0.1 by
default, so any local application can send `alert`/`status` commands over HTTP.

The dcagent package installs the bridge. This directory also contains an
example Home Assistant integration (`rest_command.yaml`, `automations.yaml`,
`secrets.yaml.example`).

## Setup

The dcagent package installs `dcagent-http-bridge` under `/usr/bin`, a default
`/etc/dcagent/dcagent-http-bridge.conf`, and a systemd unit. On install it also
generates a bearer token at
`/etc/dcagent/dcagent-http-bridge.token` (mode 0600, owner `dcagent`).

1. Ensure the dcagent service runs and creates its socket (default
   `/run/dcagent/dcagent.sock`).
2. Enable and start the bridge:
   `sudo systemctl enable --now dcagent-http-bridge.service`
   The unit binds to `dcagent.service` and runs as the `dcagent` user.
3. Read the token if you want to call the bridge directly:
   `sudo cat /etc/dcagent/dcagent-http-bridge.token`

When running from a source checkout instead of the package, run
`dcagent-http-bridge.py` directly and generate a token yourself
(`openssl rand -hex 32 > /etc/dcagent/dcagent-http-bridge.token`, `chmod 600`).

## Usage

Start the bridge (the systemd unit does this):

```bash
dcagent-http-bridge --socket /run/dcagent/dcagent.sock --port 8099
```

Send an alert:

```bash
curl -sS -X POST http://127.0.0.1:8099/alert \
  -H "Authorization: Bearer $DCAGENT_HTTP_BRIDGE_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"category":"leak-kitchen","message":"water"}'

# Re-send an unchanged alert at most once per hour (repeat throttle):
curl -sS -X POST http://127.0.0.1:8099/alert \
  -H "Authorization: Bearer $DCAGENT_HTTP_BRIDGE_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"category":"leak-kitchen","message":"water","dedup":"1h"}'
```

Send a status value:

```bash
curl -sS -X POST http://127.0.0.1:8099/status \
  -H "Authorization: Bearer $DCAGENT_HTTP_BRIDGE_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"key":"40_ha","value":"ok"}'
```

Or talk to the socket directly (no HTTP/token) with netcat. Use `nc -N` to
close the connection after EOF:

```bash
echo 'alert leak-kitchen water' | nc -UN /run/dcagent/dcagent.sock
echo 'status 40_ha ok' | nc -UN /run/dcagent/dcagent.sock
```

## Home Assistant Integration

Refer to `notify-rest.yaml`, `automations.yaml`, `rest_command.yaml` and
`secrets.yaml.example` in this directory for how to call the bridge from Home
Assistant.

Add `notify-rest.yaml` to your HA configuration and the automations from
`automations.yaml`. The Authorization header is loaded from `secrets.yaml` via
`!secret dcagent_token` (see `secrets.yaml.example`); it must hold the same
token as the bridge. `rest_command.yaml` is the advanced alternative for
per-call control.

## Notify service

HA's built-in `notify.rest` platform can target the bridge directly, so alerts
and status updates work from any automation without hand-written REST commands.
See `notify-rest.yaml`.

The notification **title** is sent as the alert **category**
(`title_param_name: category`), so one notifier covers many alarms and each
automation picks its own category by setting a title. The bridge filters the
title into a valid category: it lowercases, replaces whitespace with hyphens,
drops characters outside `[a-z0-9_.:-]`, and truncates to 64 chars. For example
`🚨 Water leak kitchen!` becomes `water-leak-kitchen`, and the chat message is
`water-leak-kitchen: water leak detected`. Titles that filter to nothing fall
back to `ha-alert`; HA's default title `Home Assistant` becomes `home-assistant`.

Each notifier also bakes in a **dedup** interval, because the HA notification UI
exposes only message/title/target and cannot set per-call JSON fields:

| Notifier | `dedup` | Behaviour |
|---|---|---|
| `notify.dcagent_alert` | `0` | send every notification |
| `notify.dcagent_note1h` | `3600` | re-send an unchanged alert at most hourly |
| (omit `dedup`) | — | dcagent default: suppress identical repeats until the message changes |

Example usage:

```yaml
automation:
  - alias: "Leak alert"
    trigger:
      - platform: state
        entity_id: binary_sensor.leak_kitchen
        to: "on"
    action:
      - service: notify.dcagent_note1h
        data:
          title: "Water leak kitchen"
          message: "water leak detected"

  - alias: "Leak clear"
    trigger:
      - platform: state
        entity_id: binary_sensor.leak_kitchen
        to: "off"
    action:
      - service: notify.dcagent_note1h
        data:
          title: "Water leak kitchen"
          message: ""

  - alias: "HA heartbeat"
    trigger:
      - platform: time_pattern
        minutes: "/5"
    action:
      - service: notify.dcagent_status
        data:
          message: "ok"
```

For per-call control from YAML or scripts, use `rest_command.dcagent_alert` (see
`rest_command.yaml`), which accepts `category`, `message` and an optional
`dedup`.

## HTTP API

All requests require `Authorization: Bearer <token>`.

| Method | Path | Body | Success | Error responses |
|---|---|---|---|---|
| GET | `/health` | — | `200 {"status":"ok"}` | `401` |
| POST | `/alert` | `{"category": "...", "message": "...", "dedup": "1h"}` | `200 {"status":"ok"}` | `400` invalid message/dedup, `401` unauthorized, `503` socket write failed |
| POST | `/status` | `{"key": "...", "value": "..."}` | `200 {"status":"ok"}` | `400` invalid key/value, `401`, `503` |

Validation: `category` is filtered (not rejected) into `^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$`
— lowercased, whitespace to hyphens, disallowed characters removed, truncated to
64 chars, falling back to `ha-alert` when empty. `dedup` is an optional duration
(`30s`, `5m`, `1h`, `1h30m`, or plain seconds; `0` disables the repeat
throttle) and is forwarded to the agent. Messages and values are single-line,
stripped, max 500 chars; keys have no whitespace and are max 64 chars; request
bodies are capped at 8192 bytes. Deduplication and rate limiting happen in
dcagent, not the bridge.

## CLI reference

| Option | Default | Description |
|---|---|---|
| `--host` | `127.0.0.1` (env `DCAGENT_HTTP_BRIDGE_HOST`) | Listen address; loopback only |
| `--port` | `8099` (env `DCAGENT_HTTP_BRIDGE_PORT`) | Listen port |
| `--socket` | env `DCAGENT_LISTEN_SOCKET` (`/run/dcagent/dcagent.sock`) | dcagent socket path |
| `--token-file` | env `DCAGENT_HTTP_BRIDGE_TOKEN_FILE` | File containing the bearer token |
| `--token` | env `DCAGENT_HTTP_BRIDGE_TOKEN` | Inline token (visible in `ps`; prefer `--token-file`) |

## Configuration

| Variable | Default | Description |
|---|---|---|
| `DCAGENT_HTTP_BRIDGE_HOST` | `127.0.0.1` | Listen address (loopback only) |
| `DCAGENT_HTTP_BRIDGE_PORT` | `8099` | Listen port |
| `DCAGENT_HTTP_BRIDGE_TOKEN_FILE` | — | Bearer token file (mode 0600) |
| `DCAGENT_HTTP_BRIDGE_TOKEN` | — | Inline bearer token (avoid; visible in `ps`) |
| `DCAGENT_LISTEN_SOCKET` | `/run/dcagent/dcagent.sock` | dcagent socket path |
| `DCAGENT_HTTP_BRIDGE_LOG_LEVEL` | `info` | Log level (`debug`, `info`, `warning`, `error`) |

Authentication failures, invalid requests and socket write errors are logged to
stderr, so they appear in `journalctl -u dcagent-http-bridge`.

## Security notes

- Bridge binds to 127.0.0.1 only; never expose to LAN.
- Token file must be mode 0600; so must `/etc/dcagent/dcagent-http-bridge.conf`
  if it contains a token. Do not pass `--token` on the command line (visible in
  `ps`).
- The dcagent socket is `0660`, owned by `dcagent:dcagent`. dcagent's
  `SO_PEERCRED` check allows the owner, root, and members of the `dcagent`
  group (primary or supplementary). External action scripts can therefore run
  as a user in the `dcagent` group and send `alert`/`status` without being
  `dcagent` or root.
- Categories are filtered to `^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$` (lowercase,
  whitespace to hyphens, disallowed characters removed, max 64 chars).
- Messages are single line, stripped, max 500 chars.
- Status keys: no whitespace, max 64 chars.
- Request bodies are capped at 8192 bytes (larger requests get 400).
- The bridge does not rate limit; dedup and global caps live in dcagent.

## Category conventions

Prefix categories to group related alerts, e.g. `leak-kitchen`,
`smoke-living`. Clear alerts by sending an empty message (recovery path). When
using `notify.rest`, the notification title is filtered into the category (see
above), so keep titles short and alphanumeric.
