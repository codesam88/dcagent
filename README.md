# dcagent

`dcagent` is a lightweight agent for monitoring Linux systems. It provides
out-of-band heartbeat and alerting for small or privately managed networks.

`dcagent` leverages the [Delta Chat](https://delta.chat) messaging system,
where accounts are free and nobody judges you for talking to bots.

**Features:**
- **Heartbeat** — bots can monitor each other over a dedicated channel
- **Alerts** — send notifications to an admin or group chat
- **Socket relay** — local programs send messages via a Unix domain socket

## Command Reference

### CLI & Chat Commands

| Feature | CLI (bot.py) | Chat (agent.py) | Notes |
|---|---|---|---|
| Help | `-h` / `--help` | `/help` ★ | |
| Version | `-v` / `--version` | `/version` ★ | |
| Init account | `init ADDR [PASS]` | — | Register DC account |
| Config | `config [KEY [VAL]]` | — | Get/set DC account config |
| Admin chat | `admin [INVITE]` | `/admin [INVITE]` ★ | Print or join given invite for admin control (CLI prints link + QR code) |
| Alert chat | `alert [INVITE]` | `/alert [INVITE]` ★ | Print or join given invite for alert/notifications (CLI prints link + QR code) |
| Heartbeat chat | `heartbeat [INVITE]` | `/heartbeat [INVITE]` ★ | Print or join given invite for heartbeat protocol (CLI prints link + QR code) |
| Serve | `serve [opts]` | — | Start the agent (including socket listener and heartbeat threads) |

### Serve Options

| Option | Default | Description |
|---|---|---|
| `--listen-socket PATH` | env `DCAGENT_LISTEN_SOCKET` | Unix domain socket path for external commands |
| `--heartbeat SECONDS` | `60` (env `DCAGENT_HEARTBEAT`) | Heartbeat broadcast interval |
| `--download-limit BYTES` | `10240` (env `DCAGENT_DOWNLOAD_LIMIT`) | Maximum download size in bytes; `0` = unlimited |
| `--testmode` | off | Enable the `dcmsg` socket command (testing only) |

Global options: `-v` / `--version`, `--account-db PATH` (env `DCAGENT_ACCOUNT_DB`),
`--log-file PATH` (env `DCAGENT_LOG_FILE`), `--log-level LEVEL` (env `DCAGENT_LOG_LEVEL`).

### Additional Chat Commands

| Command | Syntax | Description |
|---|---|---|
| Ping | `/ping` ★ | Respond with pong |
| List chats | `/chats` ★ | List managed chat IDs |
| Leave chat | `/leave CHATID` ★ | Leave and unregister a chat |

★ admin only — all chat commands require membership in an admin chat.

The full CLI reference is available via `dcagent --help`, `dcagent <command> --help`,
and `man dcagent` (installed by the Debian/Ubuntu package; regenerate locally with
`make man`).

### Socket Commands

The Unix domain socket is a request/response interface for external processes (e.g. monitoring scripts) running on the same host.
Commands are newline-delimited; each line starts with a command word followed by space-separated arguments.
Each command returns a single `ok: ...` or `error: ...` response line; send `quit` to close the connection.
The connection stays open for multiple commands; `dcagent-send` closes it
automatically (raw `nc -UN` is only needed for direct socket diagnostics and
requires a separately installed netcat).

| Command | Syntax | Description |
|---|---|---|
| `alert` | `alert [--dedup=DURATION] <category> [message]` | Send message to all alert chats (or the first admin chat when no alert chat is configured). See handling of alert messages for details. |
| `status` | `status <key> <value>` | Set bot status. See handling of bot status field for details. |
| `dcmsg` | `dcmsg <message>` | Send a raw message to all admin chats (only available in `--testmode`). |

### Sending from scripts

`dcagent-send` is installed by the package (`/usr/bin/dcagent-send`) and sends
alert/status commands to the bot. With arguments it sends a single command:

```bash
dcagent-send alert [--dedup=DURATION] <category> [message]
dcagent-send status <key> <value>
```

Without arguments it forwards stdin verbatim, which is how cron pipelines feed
the bot:

```bash
/etc/dcagent/root-actions/security-updates-alert | dcagent-send
```

It resolves the socket from `$DCAGENT_LISTEN_SOCKET`, then
`/etc/dcagent/dcagent.conf`, then `/run/dcagent/dcagent.sock`. It is a Python
stdlib client and needs no netcat; raw `nc -U` diagnostics require a
separately installed netcat.

## Requirements

- Python 3.12+
- [uv](https://docs.astral.sh/uv/)

## Quick start

### 1. Install dependencies

```bash
make setup-dev
```

This installs `uv` if it is missing, then installs the project and all
development dependencies (`ruff`, `pytest`, `pre-commit`, `shiv`, ...).
If you already have `uv`, `uv sync` is equivalent.

### 2. Create a chatmail account for the agent

```bash
uv run dcagent init DCACCOUNT:https://nine.testrun.org/new
```

> **FYI:** Replace `nine.testrun.org` with any other
> [chatmail relay](https://chatmail.at/relays), or even a regular email account:
> ```bash
> uv run dcagent init bot@example.com MyPassword
> ```

### 3. Configure the agent

Set the display name and status:

```bash
uv run dcagent config displayname "My Agent"
uv run dcagent config selfstatus "Agent ready"
```

Optionally set an avatar:

```bash
uv run dcagent config selfavatar ./avatar.png
```

### 4. Setup Admin Channel

The `/admin` chat command manages admin group chats. Admins can use this command
to generate invite links to the bot's admin group chat. The group is named after
the bot (e.g. `My Agent admins`). Send `/admin` in a chat to get an invite link.

At least one admin or alert chat must be configured before `serve` starts: if
neither exists, `serve` logs a warning and exits with an error. An admin chat is
optional only when an alert chat exists; without an admin chat, chat commands
are unavailable.

Alternatively, set up the admin channel via CLI:

```bash
uv run dcagent admin
```

This prints the invite link with a scannable, standard-orientation terminal
QR code (compact width targets up to about 60 columns; very long invite URLs
may exceed it because the quiet zone is kept at a minimum). Set
`DCAGENT_QR_BACKGROUND=light|dark` to choose standard (default) or inverted
colors; the inverted style may not scan in apps that only read
standard-polarity QR codes. All accounts present in any admin chat are
considered admins. Multiple admin chats are supported.

A command is accepted only if it originates in a configured admin chat AND its
sender (`msg.from_id`) is an enrolled admin. Enrolled admins are current members
of configured admin groups, tracked by Delta Chat contact ID in
`ui.admin_contacts`; names and addresses are resolved for display only. The
roster is reconciled at startup, every 5 s (TTL), on CHAT_MODIFIED /
CONTACTS_CHANGED events, and on `/chats`; `/chats` lists managed chats by name
and ID and enrolled admins as `Name <address>`. Existing installs migrate
automatically: current members of existing `ui.admin_chats` populate the roster
at the first refresh; legacy 1:1 or broadcast admin entries contribute nothing
and should be replaced by group joins.

Admin/alert/heartbeat targets must be private groups the bot can post in: a
Delta Chat channel the bot joins is read-only from its side and is rejected.
Join an existing group with `uv run dcagent admin <invite>` (likewise `alert`,
`heartbeat`) or by sending `/admin <invite>` from an existing admin chat
(likewise `/alert`, `/heartbeat`). A shared group is the recommended alert
target for multiple bots and is required for a joint heartbeat group where
bots monitor each other.

Bot-created chats are protected groups named after the bot's display name; they
can be renamed in the Delta Chat client (group profile -> edit name). dcagent
identifies chats by ID, so renaming needs no reconfiguration.

### 5. Start the agent

```bash
uv run dcagent serve
```

Once the bot is running, chat commands are available from an admin chat. See [Command Reference](#command-reference) for the full list.

### 6. Set up alert recipients (optional)

Alert chats receive all notifications from monitoring scripts. Admins can use the
`/alert` chat command to create or join alert chats. The bot's alert group is
typically named after the bot (e.g. `My Agent alerts`). Targets must be private
groups the bot can post in (see section 4); join one with `uv run dcagent alert
<invite>` or `/alert <invite>`. A shared group is recommended when several bots
send alerts. If no alert chat is configured, alerts go to the first admin chat
instead.

### 7. Set up heartbeat monitoring (optional)

Multiple agents can monitor each other's liveness by joining a shared heartbeat
group. Use the `/heartbeat` chat command (admin only) to create or join a
heartbeat chat. Targets must be private groups the bot can post in (see section 4);
join one with `uv run dcagent heartbeat <invite>` or `/heartbeat <invite>`.
Once connected, agents periodically broadcast heartbeats. If a
node stops responding, the master node sends an offline alert to all alert chats
(or the first admin chat when no alert chat is configured).
Recovery is also detected and alerted. The heartbeat sender runs only when a
heartbeat chat is configured; without one the agent starts with heartbeat
disabled and sends no pings.
See [docs/heartbeat.md](docs/heartbeat.md)
for the full protocol spec.

### 8. Send external commands

The agent can accept commands from a Unix domain socket.

Start the agent with `--listen-socket` (or set `DCAGENT_LISTEN_SOCKET`):

```bash
uv run dcagent serve --listen-socket /tmp/dcagent.sock
```

Then send commands to the socket with `dcagent-send` (raw `nc -UN` also works):

```bash
# Send an alert
echo "alert disk-usage-root disk 95% full" | dcagent-send

# Clear an alert (sends recovery message on first clear)
echo "alert disk-usage-root" | dcagent-send

# Update status
echo "status disk 95%" | dcagent-send

# Send a message to admin chats (testmode only)
uv run dcagent serve --listen-socket /tmp/dcagent.sock --testmode
# Then: echo "dcmsg Test message to admin" | dcagent-send
```

Each command returns a single `ok: ...` or `error: ...` line. The agent creates
parent directories for the socket path and removes a stale socket before binding.

The socket is created with mode `0660`, owned by `dcagent:dcagent`, so the
owner and members of the `dcagent` group can connect. On Linux, accepted
connections are also checked via `SO_PEERCRED` and rejected unless the peer is
root, the bot's user, or a member of the bot's group (primary or supplementary).
Concurrent connections are capped at 16, lines are limited to 4096 bytes, and
each connection may send at most 64 commands.

**Handling of Status Inputs**

- `status` inputs are aggregated in a key-value dictionary
- The overall bot status is created by concatenating the list of status
  values, sorted based on their keys.

**Testmode**

The `--testmode` flag enables the `dcmsg` command for sending messages to admin chats.
This is useful for integration tests or manual testing of chat command handlers.
Testmode must stay off in production; never pass `--testmode` to the systemd service.

**Handling of Alert Inputs**

- `alert` inputs are deduplicated per category: an identical repeat is ignored
  until the message changes.
- `--dedup=DURATION` adds a repeat throttle: an unchanged message is re-sent at
  most once per `DURATION` (`30s`, `5m`, `1h`, `1h30m`, or plain seconds).
  `--dedup=0` disables the throttle and sends every repeat. The default is the
  value of `DCAGENT_ALERT_DEDUP`, which is infinite when unset: identical repeats
  stay suppressed until the message changes, so existing scripts keep the
  historical behaviour.
- Changed messages are always sent immediately, even while a repeat throttle is
  active.
- Transitioning from non-empty to empty message is called 'recovery' and causes
  the agent to send a special message: `<category>: recovered (was: <previous message>)`.
  Recovery is never delayed by the repeat throttle.
- Global send caps bound total alert traffic: `DCAGENT_ALERT_MAX_PER_MINUTE`
  (default 20) and `DCAGENT_ALERT_MAX_PER_HOUR` (default 120). Set to 0 to
  disable. Alerts exceeding a cap are answered with
  `ok: alert suppressed (global rate limit)`.
- Status updates are throttled per key by `DCAGENT_STATUS_DEDUP` (default 60s,
  0 = disable).

Since categories are included with the alert and recovery messages, they should
be human-readable and the message should avoid repeating information already
contained in the category. For instance, a temperature-alarm script can use the
individual sensor names as part of the category, thus supporting
multiple/parallel alarm types.

```bash
examples/actions/disk-space-alert | dcagent-send
```

## HTTP bridge

`dcagent-http-bridge` is a loopback HTTP/REST bridge to dcagent's Unix socket,
installed by the package for local applications that expect an HTTP interface.
It is a pass-through: it validates and filters input, then forwards a single
`alert`/`status` command to the socket. Deduplication and rate limiting live in
the agent, not the bridge.

The `examples/home-assistant/` directory contains an experimental Home Assistant
example (REST commands and automations; not yet validated end-to-end). See
[examples/home-assistant/README.md](examples/home-assistant/README.md) for setup,
usage, the HTTP API reference, and the bridge CLI/configuration reference.

## Deployment

To run dcagent as a system service, use the provided `setup.sh` helper.

### Install

```bash
# Clone or download the repo, then:
sudo examples/systemd/setup.sh
```

The script downloads the latest release binary for your architecture from the
[releases page](../../releases), creates a dedicated system user, installs the
systemd unit and environment file, creates a chatmail account, and prints the
admin group invite link.

To use a locally built binary instead:

```bash
make dist
make install   # calls setup.sh --pyz dist/dcagent-<arch>.pyz
```

Pass `--launch` to enable and start the service immediately:

```bash
sudo examples/systemd/setup.sh --launch
```

### Uninstall

```bash
sudo examples/systemd/setup.sh --uninstall   # or: make uninstall
```

This stops and disables the service, removes the binary and systemd unit, and
deletes the `dcagent` user. It preserves both `/etc/dcagent/` (which may
contain your alert and status scripts) and `/var/lib/dcagent/` (the Delta Chat
account database); the script prints the exact command to remove the account
data manually when you no longer need it.

To delete the account database during uninstallation as well:

```bash
sudo examples/systemd/setup.sh --uninstall --purge-home   # or: make purge
```

### Debian/Ubuntu package

The release workflow publishes `.deb` packages for amd64 and arm64, targeting
Debian 13 (trixie) and Ubuntu 24.04 (noble). Download the package for your
architecture from the [releases page](../../releases) and install it with:

```bash
sudo apt install ./dcagent_<version>_<arch>.deb
```

The package creates a `dcagent` system user and installs the systemd unit,
`/etc/dcagent/dcagent.conf`, and `/etc/default/dcagent`. It does not start the
service by default because an account must be configured first. To auto-start,
set `DCAGENT_ENABLE=1` in `/etc/default/dcagent`, or configure and start it
manually:

```bash
sudo dcagent init <ADDR>
sudo systemctl enable --now dcagent
```

To build a package locally from a release binary:

```bash
make dist
make deb
```

### Configuration

The package installs `/etc/default/dcagent` with generic defaults for the
service. The maintainer scripts and the systemd unit source it before
`/etc/dcagent/dcagent.conf`, so application settings win.

| Variable | Default | Description |
|---|---|---|
| `DCAGENT_ENABLE` | `0` | Enable and start the service during installation/upgrade. An already-enabled service is restarted on upgrades regardless of this flag. |
| `DCAGENT_CONFIG_PATH` | `/etc/dcagent` | Root configuration directory. |

The service reads runtime settings from `$DCAGENT_CONFIG_PATH/dcagent.conf`;
action scripts may also load per-script overrides from
`$DCAGENT_CONFIG_PATH/conf.d/<script>.conf`.

Key settings:

| Variable | Default | Description |
|---|---|---|
| `DCAGENT_LISTEN_SOCKET` | `/run/dcagent/dcagent.sock` | Unix domain socket path for external commands |
| `DCAGENT_HEARTBEAT` | `60` | Heartbeat broadcast interval (seconds) |
| `DCAGENT_DOWNLOAD_LIMIT` | `10240` | Maximum download size in bytes (`0` = unlimited); the bot only needs small text messages |
| `DCAGENT_LOG_LEVEL` | `info` | Log level (`debug`, `info`, `warning`, `error`) |

### Action scripts

Action scripts live under `$DCAGENT_CONFIG_PATH/actions` and can read optional per-script config from `$DCAGENT_CONFIG_PATH/conf.d/`.
`dcagent-run-actions` batch-runs the dcagent user's crontab and is used by the service to refresh alerts and status on startup. It waits for the agent socket to be ready first, so startup actions don't fail while the service is still binding it.
The installer adds the `dcagent` user to the `crontab` group (so `crontab -l` works under the
service's `NoNewPrivileges` setting) and installs a default crontab if none exists; an existing
crontab that differs from the default is left untouched.

See `examples/README.md` and `examples/actions/README.md` for the scheduling layout and helper details.

Place executable scripts in `$DCAGENT_CONFIG_PATH/actions` and enable them for a
given interval by creating a symlink into the desired cron interval directory,
for example:

```bash
ln -s "$DCAGENT_CONFIG_PATH/actions/disk-space-alert" "$DCAGENT_CONFIG_PATH/cron/hourly.d/"
```

Scripts that need root (for example, `security-updates-alert`, which refreshes
the apt cache) are installed under `$DCAGENT_CONFIG_PATH/root-actions/`. They
are not scheduled by dcagent; wire them into a root cron job yourself, e.g.:

```cron
0 * * * * root /etc/dcagent/root-actions/security-updates-alert | dcagent-send
```

See `examples/root-actions/README.md`.

Action scripts should write single-line commands to stdout:

```bash
#!/usr/bin/env bash
echo 'alert my_alert something went wrong'
echo "status my_key some value"
```

Ready-made example scripts are in `examples/actions/`.
They output alerts and status updates that can be sent to the socket:

```bash
examples/actions/disk-space-alert | dcagent-send
```

### Usage

The unit runs as the `dcagent` user, restarts on failure, and listens on a Unix domain socket
for external commands.

Send alerts or status updates via the socket:

```bash
echo "alert Disk /data is 95% full" | dcagent-send
echo "status 01_reboot [needs-reboot]" | dcagent-send
```

To grant another user access, add it to the `dcagent` group (the socket is
`0660`, owned by `dcagent:dcagent`):

```bash
sudo usermod -aG dcagent <user>
```

That user can then run `dcagent-send`. The bot also verifies the
peer via `SO_PEERCRED` (owner, root, or `dcagent` group member, primary or
supplementary). Keep the group restricted to trusted monitoring users.

Check status and logs:

```bash
systemctl status dcagent
journalctl -u dcagent -f
```

### Security hardening

The provided systemd unit applies sandboxing: no new privileges, a strict
read-only filesystem with writes limited to `/var/lib/dcagent` and
`/run/dcagent`, a private `/tmp`, restricted address families and namespaces,
a system call filter, an empty capability bounding set, and resource limits
(`MemoryMax=512M`, `CPUQuota=50%`, `UMask=0077`).

The bot enforces additional protections in userspace:

- all chat commands are admin-only;
- downloads are capped by `DCAGENT_DOWNLOAD_LIMIT` (default 10 KiB);
- the Unix socket is `0660` (`dcagent:dcagent`), verifies the peer via
  `SO_PEERCRED` (owner, root, or group member), and bounds connections, line
  length, and commands per connection;
- heartbeat sender addresses are derived from the authenticated Delta Chat
  contact rather than the message payload, and tracked nodes are bounded.

Keep `--testmode` disabled in production.

## Development

## Components

- **`src/dcagent/`** — package source: `agent.py` (runtime, socket listener, chat handlers), `bot.py` (CLI, account lifecycle), `heartbeat.py` (heartbeat protocol)
- **`tests/`** — unit tests (pytest + mocks) and integration tests
- **`docs/`** — protocol and feature documentation
- **`examples/`** — monitoring scripts for alerts and status, plus systemd service setup
- **`pyproject.toml`** / **`Makefile`** — project config and developer shortcuts

### Useful commands

The most common commands are wrapped into makefile helpers:

| Command      | Purpose |
|--------------|---------|
| `make setup-dev` | Install uv (if needed) and all project/dev dependencies |
| `make run`   | Start the agent |
| `make check` | Run linter, pytest, and pre-commit hooks |
| `make test`  | Run all tests (check + integration tests) |
| `make format`| Format code with ruff |
| `make clean` | Remove build/cache artifacts |
| `make help`  | Show all targets |


You can look them up in the Makefile and call directly, e.g.:

```bash
# Run the agent
uv run dcagent serve

# Run with verbose logging
uv run dcagent --log-level debug serve

# Enable deltachat core (Rust) debug output
RUST_LOG=debug uv run dcagent serve

# Run tests
uv run pytest -v

# Run linter
uv run ruff check

# Format code
uv run ruff format
```


## References

- [Write a Bot – bots.delta.chat](https://bots.delta.chat/quickstart.html)
- [deltabot-cli-py](https://github.com/deltachat-bot/deltabot-cli-py)
- [deltachat2 library](https://github.com/adbenitez/deltachat2)
- [Echo bot examples in multiple languages](https://github.com/deltachat-bot/echo)
