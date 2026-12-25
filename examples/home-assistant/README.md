# Home Assistant integration

Loopback-only HTTP bridge between Home Assistant and dcagent's Unix domain
socket. The bridge runs on the same host as dcagent and listens on 127.0.0.1.

## Setup

The dcagent package installs `dcagent-http-bridge` under `/usr/bin`, a default
`/etc/dcagent/dcagent-http-bridge.conf`, and a systemd unit. On install it also
generates a bearer token at
`/etc/dcagent/dcagent-http-bridge.token` (mode 0600, owner `dcagent`).

1. Ensure the dcagent service runs and creates its socket (default
   `/run/dcagent/dcagent.sock`).
2. Read the generated token and add it to Home Assistant as a secret:
   `sudo cat /etc/dcagent/dcagent-http-bridge.token`
3. Enable and start the bridge:
   `sudo systemctl enable --now dcagent-http-bridge.service`
   The unit binds to `dcagent.service` and runs as the `dcagent` user.
4. Add `rest_command.yaml` to HA configuration and automations from
   `automations.yaml`. `rest_command.yaml` loads the Authorization header from
   `secrets.yaml` via `!secret dcagent_auth_header` (see `secrets.yaml.example`);
   it must hold the same token as the bridge.

When running from a source checkout instead of the package, copy
`dcagent-http-bridge.py` somewhere on `PATH` (or run it directly), create the
token yourself (`openssl rand -hex 32 > /etc/dcagent/dcagent-http-bridge.token`,
`chmod 600`), and point the unit's `ExecStart` at your copy.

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
  -d '{"category":"ha-leak-kitchen","message":"water"}'
```

Send a status value:

```bash
curl -sS -X POST http://127.0.0.1:8099/status \
  -H "Authorization: Bearer $DCAGENT_HTTP_BRIDGE_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"key":"40_ha","value":"ok"}'
```

Or talk to the socket directly (no HTTP/token) with netcat:

```bash
echo 'alert ha-leak-kitchen water' | nc -U /run/dcagent/dcagent.sock
echo 'status 40_ha ok' | nc -U /run/dcagent/dcagent.sock
```

The example `dcagent-send` helper in `examples/home-assistant/` wraps the same
socket write with input sanitization; copy it to `PATH` if you prefer a command.

## HTTP API

All requests require `Authorization: Bearer <token>`.

| Method | Path | Body | Success | Error responses |
|---|---|---|---|---|
| GET | `/health` | — | `200 {"status":"ok"}` | `401` |
| POST | `/alert` | `{"category": "...", "message": "..."}` | `200 {"status":"ok"}` | `400` invalid category/message, `401` unauthorized, `429` rate limited, `503` socket write failed |
| POST | `/status` | `{"key": "...", "value": "..."}` | `200 {"status":"ok"}` | `400` invalid key/value, `401`, `429`, `503` |

Validation: category must match `^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$`; messages and
values are single-line, stripped, max 500 chars; keys have no whitespace and are
max 64 chars; request bodies are capped at 8192 bytes. Rate limit: one write per
category (alerts) or per key (status) every 5 seconds.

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

## Security notes

- Bridge binds to 127.0.0.1 only; never expose to LAN.
- Token file must be mode 0600; so must `/etc/dcagent/dcagent-http-bridge.conf` if it
  contains a token. Do not pass `--token` on the command line (visible in `ps`).
- The dcagent socket is `0660`, owned by `dcagent:dcagent`. dcagent's
  `SO_PEERCRED` check allows the owner, root, and members of the `dcagent`
  group (primary or supplementary). External action scripts can therefore run
  as a user in the `dcagent` group and send `alert`/`status` without being
  `dcagent` or root.
- Category regex: `^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$`.
- Messages are single line, stripped, max 500 chars.
- Status keys: no whitespace, max 64 chars.
- Request bodies are capped at 8192 bytes (larger requests get 400).
- Rate limits: one write per category for alerts, one per key for status,
  every 5 seconds.

## Category conventions

Use `ha-<domain>-<object>` for alerts, e.g. `ha-leak-kitchen`, `ha-smoke-living`.
Clear alerts by sending empty message (recovery path).

## Status example

Low-churn key example: `status 40_ha <value>`.

## MQTT alternative

See `mqtt-alternative.yaml` for publishing via MQTT to a subscriber that writes
to the dcagent socket. It can pipe directly to `nc -U`, or use the example
`dcagent-send` helper from `examples/home-assistant/`. The socket path comes from
`DCAGENT_LISTEN_SOCKET` (default `/run/dcagent/dcagent.sock`) and netcat must
support Unix sockets (`nc -U`).
