# Copilot Instructions for dcagent

## Commands

```bash
make setup-dev         # Install uv (if needed) and all project/dev dependencies
make test              # Full test suite: offline checks + online integration tests
make check             # Offline checks: ruff, pytest, pre-commit file hygiene
make workflow-lint     # Lint GitHub Actions workflows (actionlint + zizmor)
make format            # Auto-fix ruff lint and format
make deb               # Build the .deb package
make deb-check         # Build and validate the .deb (lintian + clean-container install)
make run               # Start the agent (uv run dcagent serve)
make clean             # Remove build artifacts

uv run ruff check --fix                                         # Lint with auto-fix
uv run pytest                                                   # All unit tests
uv run pytest tests/test_dcagent.py::test_socket_dispatch_alert_success  # Single test
```

## Architecture

The package lives in `src/dcagent/` and is split into three modules:

- **`bot.py`** — CLI argument parsing, account lifecycle commands (`init`, `config`, `admin`, `alert`, `heartbeat`, `serve`), and a minimal stub `run_bot()` that the event loop calls.
- **`agent.py`** — Overrides `run_bot()` with the full implementation: registers message handlers and starts the Unix socket listener thread. It is the CLI entry point (`dcagent = "dcagent.agent:main"`).
- **`heartbeat.py`** — Heartbeat sender thread and handler. Sender addresses are derived from `rpc.get_contact(...)` rather than the message payload; tracked nodes are bounded.

Two concurrent execution paths run at runtime:

1. **Event loop** — `deltachat2.Bot` dispatches incoming Delta Chat messages to handlers registered as a list of `(handler_fn, event_filter)` tuples. Handler signature: `(bot: Bot, accid: int, event) -> None`. All chat commands (`/help`, `/ping`, `/version`, `/alert`, `/admin`, `/heartbeat`, `/chats` and `/leave`) are admin-only: `_is_authorized_admin` requires the chat to be in `ui.admin_chats` and the sender to be in the admin roster (members of the admin chats).

2. **Socket listener thread** — Started as a daemon thread if `--listen-socket PATH` is passed to `serve`. Reads newline-delimited text commands (`alert`, `status`, `dcmsg`) from a Unix domain socket (mode `0660`, group `dcagent`), checks peer credentials via `SO_PEERCRED` (owner, root, or group member), bounds concurrency/lines/commands, handles each client in its own daemon thread, and returns a single `ok:`/`error:` line per command (`quit` replies `ok: goodbye`). Testmode (`dcmsg`) must stay off in production.

RPC calls use `deltachat2.Rpc` (a `deltachat2` client). Bot-level configuration is persisted via `rpc.set_config(accid, "ui.<key>", value)` — e.g. `ui.admin_chats` stores the admin group chat IDs.

`AgentError` is raised for fatal user-facing errors; it is caught at the top level, logged, and exits with code 1.

## Conventions

- **Private helpers** use a leading underscore: `_socket_dispatch`, `_socket_listener_unix`, `_ensure_unix_socket`, `_handle_client`.
- **Constants** are `UPPER_CASE`; timeout constants are prefixed with underscore: `_JOIN_TIMEOUT`, `_INIT_TIMEOUT`.
- **Section comments** divide source files — `agent.py` uses: `# Socket listener`, `# Chat handlers`, `# Full run_bot`, `# Entry point`.
- **Ruff** enforces line length 120, pycodestyle errors (`E`), pyflakes (`F`), and isort (`I`).
- **Error handling**: log and continue for socket I/O errors; `sys.exit(1)` only for fatal setup failures (e.g. SecureJoin timeout, account not configured).

## Testing

Unit tests are in `tests/test_dcagent.py` using `pytest` with `unittest.mock.MagicMock` for the RPC layer. Integration/online tests (require a live Delta Chat environment) live in `tests/integration/` and run only via `make test-online`.

After any code change, run `make check` (and `make test-online` for live integration tests) before asking for review.

## Agent Rules

- Re-read files before modifying — the user may have changed them.
- Only modify git-tracked files without asking; ask before touching untracked files.
- After tests pass, ask the user to review before committing.
- Check docs for necessary updates after changes.
