# Home Assistant integration

Loopback-only HTTP bridge between Home Assistant and dcagent's Unix domain
socket. The bridge runs on the same host as dcagent and listens on 127.0.0.1.

## Setup

1. Ensure the dcagent service runs and creates its socket (default
   `/run/dcagent/dcagent.sock`).
2. Copy `dcagent-http-bridge.py` to `/etc/dcagent/dcagent-http-bridge.py` (or any path).
3. Provision the token — prefer a token file over an inline token, and never
   pass `--token` on the command line (it is visible in `ps`):
   `openssl rand -hex 32 > /etc/dcagent/dcagent-http-bridge.token`
   `chmod 600 /etc/dcagent/dcagent-http-bridge.token`
   Set `DCAGENT_HTTP_BRIDGE_TOKEN_FILE=/etc/dcagent/dcagent-http-bridge.token` in
   `/etc/dcagent/dcagent-http-bridge.env` (`chmod 600 /etc/dcagent/dcagent-http-bridge.env`) or
   pass `--token-file /etc/dcagent/dcagent-http-bridge.token`.
4. Install systemd unit `dcagent-http-bridge.service` (BindsTo=dcagent.service).
   It runs as the `dcagent` user by default; you can also run it as a dedicated
   user that is a member of the `dcagent` group (see the socket note below).
5. Add `rest_command.yaml` to HA configuration and automations from
   `automations.yaml`. `rest_command.yaml` loads the Authorization header from
   `secrets.yaml` via `!secret dcagent_auth_header` (see `secrets.yaml.example`);
   it must hold the same token as the bridge.

## Security notes

- Bridge binds to 127.0.0.1 only; never expose to LAN.
- Token file must be mode 0600; so must `/etc/dcagent/dcagent-http-bridge.env` if it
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

See `mqtt-alternative.yaml` for publishing via MQTT to a subscriber that runs
`dcagent-send` (install it on PATH, e.g. `/usr/local/bin/dcagent-send`). The
helper reads `DCAGENT_LISTEN_SOCKET` (default `/run/dcagent/dcagent.sock`) and
requires netcat with Unix socket support (`nc -U`).
