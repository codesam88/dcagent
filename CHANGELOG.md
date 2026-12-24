# Changelog

All notable changes to dcagent are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

> **Note:** dcagent is still in pre-release development. The `v0.2.0` tag was a
> test release, not a stable release.

## [Unreleased]

### Added
- Debian/Ubuntu packages for amd64/arm64 (Debian 13, Ubuntu 24.04), built in the release workflow and attached to GitHub releases.
- Manual (`workflow_dispatch`) and `test/**` branch triggers for the release workflow.
- MIT `LICENSE` and this changelog.

### Changed
- Release workflow fetches tags so package versions resolve on non-tag builds.

## [0.2.0] - 2026-12-24 (test release)

### Added
- Hardening: download size limit, systemd sandboxing, admin-only commands, heartbeat authentication, and socket limits.
- Caching of managed chat lists and deduplication of `selfstatus` writes to reduce RPC/SQLite churn.
- GitHub Actions CI and multi-arch release workflows.
- Manual and test-branch release triggers.

### Changed
- Switched the external command transport from a named pipe to a Unix domain socket.
- Bumped `deltachat-rpc-server` to 2.73.0 (IMAP/SMTP busy-loop and full-table-scan fixes).
- `config addr` reports the primary transport address on newer cores.

### Fixed
- Heartbeat master election and display name handling.
- SIGTERM handling and account lock cleanup.
- Logging noise and documentation consistency.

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
