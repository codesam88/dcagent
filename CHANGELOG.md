# Changelog

All notable changes to dcagent are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.2.0] - 2027-01-01

Stable release of the 0.2.0 line; the `0.2.0-pre*` and `0.2.0-rc*` sections
below record the incremental pre-release history.

### Added
- `dcagent-http-bridge` and Home Assistant examples for alerts/status and action triggers over HTTP/MQTT.
- Man page, Debian/Ubuntu packages (amd64/arm64), systemd unit, and `/etc/default/dcagent`.
- Root action scripts, the `dcagent-run-actions` cron helper, and packaged `dcagent-send`.
- Alert repeat throttle (`--dedup`), global alert caps, and per-key status throttle (`DCAGENT_STATUS_DEDUP`).
- Scannable QR codes with invite links; roster-based admin authorization; `/chats` listing.
- Alerts fall back to the first admin chat when no alert chat is configured; `serve` validates that an admin or alert chat exists; the heartbeat sender starts only when a heartbeat chat is configured.

### Changed
- External command transport moved from a named pipe to a Unix domain socket.
- Admin/alert/heartbeat join targets restricted to writable groups; read-only channels and 1:1 chats rejected.
- Deduplication and rate limiting moved into the agent core.
- `deltachat-rpc-server` bumped to 2.73.0; managed chat lists cached and `selfstatus` writes deduplicated.
- Release hardening: prerelease detection, `SHA256SUMS`, changelog-driven notes, SLSA provenance, and `actionlint`/`zizmor` linting.

### Fixed
- Startup hang caused by the account lock being written inside the core accounts dir; lock acquisition is now atomic with stale/corrupt recovery.
- SecureJoin no longer blocks the event loop; a just-joined group that is momentarily unwritable is retried.
- Alerts commit only after delivery; tolerant `ui.*_chats` parsing; socket-listener setup retry; SIGTERM handler installed in `main()`.
- `setup.sh` installs example actions from the correct path and preserves account data on uninstall unless `--purge-home`.

## [0.2.0-rc10] - 2027-01-01

### Fixed
- Packaged sender/cron paths no longer depend on netcat; `dcagent-send` is a Python stdlib Unix-socket client (works around environments where the system netcat cannot connect).
- Uninstalling via `setup.sh`/`make uninstall` now preserves `/var/lib/dcagent` and its Delta Chat account database unless `--purge-home` / `make purge` is used.

## [0.2.0-rc9] - 2027-01-01

### Added
- Roster-based admin authorization: admins are tracked by Delta Chat contact ID, reconciled from configured admin groups; commands require a configured admin-chat origin.
- `/chats` now lists managed chat names and enrolled admins with handles.
- Documentation for joining existing private groups from the CLI or chat commands, sharing alert/heartbeat groups across bots, and renaming bot-created groups.

### Changed
- Admin/alert/heartbeat join targets are restricted to writable groups.

### Fixed
- Read-only broadcast channels and 1:1 chats are rejected when joining admin/alert/heartbeat chats.
- Stale admin configuration is reconciled at startup, periodically, and on chat/contact changes.
- Command replies and heartbeat alert forwarding now log and skip chats that cannot be sent to instead of failing.

## [0.2.0-rc8] - 2027-01-01

### Added
- `dcagent admin`, `alert`, and `heartbeat` now print a scannable terminal QR code together with the invite link: standard orientation by default, with an optional inverted style via `DCAGENT_QR_BACKGROUND=dark`.

## [0.2.0-rc7] - 2026-12-27

### Fixed
- `dcagent-run-actions` now waits for the agent socket at startup, so action scripts no longer die of SIGPIPE when `ExecStartPost` runs before the socket is bound.

## [0.2.0-rc6] - 2026-12-27

### Added
- `root-actions/` staging area for privileged example scripts (`security-updates-alert`), deployed to `/etc/dcagent/root-actions/` for admins to wire into their own root cron jobs.
- Packaged `dcagent-send` (`/usr/bin/dcagent-send`) with stdin streaming for cron pipelines; the socket is resolved from `$DCAGENT_LISTEN_SOCKET`, `dcagent.conf`, or `/run/dcagent/dcagent.sock`.

### Changed
- The deb ships example root actions under `/usr/share/dcagent/root-actions/` and deploys them via `postinst`.

## [0.2.0-rc5] - 2026-12-27

### Added
- The package/helper installs a default crontab for the `dcagent` user (preserving an existing, unmodified one) and creates the `cron/*.d` action directories.
- The installer adds the `dcagent` user to the `crontab` group so `crontab -l` works under the service's `NoNewPrivileges` setting.

### Changed
- Socket examples and the default crontab use `nc -UN` so the connection closes after EOF instead of hanging.
- The deb now depends on `cron` and `netcat-openbsd`.

## [0.2.0-rc4] - 2026-12-26

### Added
- `alert --dedup=DURATION` repeat throttle per category. The default keeps identical alerts suppressed until the message changes; `--dedup=0` disables the throttle.
- Configurable global alert caps (`DCAGENT_ALERT_MAX_PER_MINUTE`, `DCAGENT_ALERT_MAX_PER_HOUR`) and per-key status throttle (`DCAGENT_STATUS_DEDUP`).
- The HTTP bridge filters supplied categories (e.g. Home Assistant notification titles) into valid slugs.

### Changed
- Deduplication and rate limiting now live in the agent core; the HTTP bridge is a pass-through and no longer rate limits.
- Home Assistant `notify.rest` examples use the notification title as the alert category, with `dcagent_alert` (no throttle) and `dcagent_note1h` (hourly repeats) presets.

## [0.2.0-pre3] - 2026-12-26

### Added
- Home Assistant `notify.rest` example for the HTTP bridge.
- Bridge logging: authentication failures, invalid input and socket write errors go to journald; new `DCAGENT_HTTP_BRIDGE_LOG_LEVEL` (default `info`).

### Changed
- The systemd unit is rendered from a `@BINDIR@` template.
- New `/etc/default/dcagent` for service defaults (`DCAGENT_ENABLE`, `DCAGENT_CONFIG_PATH`); enabled services are restarted on package upgrades.

## [0.2.0-pre2] - 2026-12-25

### Added
- The HTTP bridge (`dcagent-http-bridge`) is now installed by the Debian/Ubuntu package, with a default config, systemd unit and a generated bearer token.

### Changed
- Renamed the bridge env conffile to `dcagent-http-bridge.conf`.
- `dcagent-send` is no longer packaged (kept as an example).
- Docs revised: the bridge is generic; the Home Assistant setup is an example.

## [0.2.0-pre1] - 2026-12-25

### Added
- `dcagent-http-bridge` and Home Assistant examples for sending alerts/status and triggering actions over HTTP/MQTT.
- Man page (`dcagent.1`) generated from the CLI parser and installed by the package.
- Hardening: download size limit, systemd sandboxing, admin-only commands, heartbeat authentication, and socket limits.
- Debian/Ubuntu packages for amd64/arm64 (Debian 13, Ubuntu 24.04), built in the release workflow and attached to GitHub releases.
- Release hardening: prerelease detection, `SHA256SUMS`, changelog-driven release notes, and SLSA build provenance attestation.
- CI workflow linting with `actionlint` and `zizmor`; the Makefile is now the source of truth for checks.
- Dependabot, `SECURITY.md`, `CODEOWNERS`, and `CONTRIBUTING.md`.
- MIT `LICENSE`.

### Changed
- Command socket access is now allowed for members of the `dcagent` group, not only the owner/root.
- Switched the external command transport from a named pipe to a Unix domain socket.
- Bumped `deltachat-rpc-server` to 2.73.0.
- Cached managed chat lists and deduplicated `selfstatus` writes to reduce RPC/SQLite churn.
- `setup.sh` downloads release binaries from GitHub; the legacy Forgejo workflows were removed.
- Release workflow uses the offline `make check` gate; live chatmail integration tests run on a schedule/manual trigger.
- Build provenance uses `actions/attest` (the supported successor to `attest-build-provenance`).

### Fixed
- `config addr` reports the primary transport address on newer cores.
- Release integration tests no longer block releases on flaky chatmail timing.

## [0.1.6] - 2026-04-27

### Added
- `--testmode` flag and `dcmsg` socket command.
- Socket `config` command; `/chats` and `/leave` admin commands.
- Alert and admin chat management via chat commands.
- Action scripts, cron layout, and per-script config overlays.

### Changed
- Replaced the named pipe with Unix/inet socket options.
- Removed the `alert`, `heartbeat`, and `status` CLI subcommands in favour of chat commands.
- Improved documentation and integration tests.

### Fixed
- Account database lock handling and e2e test timeouts.

## [0.1.5] - 2026-04-13

### Changed
- Use the bot display name for the default alert/admin/heartbeat group names.

## [0.1.4] - 2026-04-13

### Added
- systemd `setup.sh` deployment helper.
- `hatch-vcs` versioning.

## [0.1.3] - 2026-04-07

### Fixed
- Pass the release token to the Forgejo release action.

## [0.1.2] - 2026-04-07

### Fixed
- Release workflow action and heartbeat master election during node recovery.

### Changed
- Miscellaneous improvements to tests and provisioning.

## [0.1.1] - 2026-04-06

### Fixed
- CI PATH handling and release workflow simplification.

## [0.1.0] - 2026-04-06

### Added
- Initial release: heartbeat monitoring, alerts, and a pipe relay for local programs.
