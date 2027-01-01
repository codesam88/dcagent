"""
dcagent bot — lifecycle commands, RPC infrastructure, and CLI entry point.

Provides the do_* lifecycle commands (init, config, admin, alert, heartbeat, serve),
shared helpers, and main(). run_bot() has a minimal default implementation
that agent.py overrides with the full handler/socket stack.

Usage:
    dcagent [--account-db PATH] [--log-level LEVEL] [--log-file PATH] <subcommand> [args]

Subcommands:
    init ADDR [PASSWORD]   – configure a new account
    config [KEY [VALUE]]   – get/set account configuration
    admin [INVITE]         – print admin-group invite link and QR code, or join one via SecureJoin
    alert [INVITE]         – print alert-chat invite link and QR code, or join one via SecureJoin
    heartbeat [INVITE]     – print heartbeat-chat invite link and QR code, or join one via SecureJoin
    serve [--listen-socket PATH] [--download-limit BYTES] [--testmode]
                           – run the bot (event loop + optional socket listener)

Socket input format:
    <command> [args...]

    alert <category> [message]   update alert state; only sends if state changed
    status <key> <msg>           update status element key to msg
    dcmsg <message>              send message to admin chats (testmode only)
"""

import atexit
import logging
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from argparse import ArgumentParser, Namespace
from typing import Optional

import qrcode
from appdirs import user_config_dir
from deltachat2 import Bot, ChatType, CoreEvent, EventType, IOTransport, JsonRpcError, Rpc, SpecialContactId

APP_NAME = "dcagent"
_JOIN_TIMEOUT = 60
_INIT_TIMEOUT = 120
# Soft target for the rendered QR width. Very long invite URLs can exceed it
# because the quiet-zone border is never reduced below 1 module.
_QR_TARGET_WIDTH = 58

_ADMIN_ROSTER_TTL = 5.0
_ADMIN_ROSTER_CACHE: dict[int, tuple[float, frozenset[int]]] = {}
_ADMIN_CONTACTS_KEY = "ui.admin_contacts"

log = logging.getLogger(__name__)

# Track the current account database for lock cleanup
_LOCKED_ACCOUNT_DB: Optional[str] = None


def _atexit_cleanup() -> None:
    """Clean up lock file on exit."""
    global _LOCKED_ACCOUNT_DB
    if _LOCKED_ACCOUNT_DB:
        _remove_dcagent_lock(_LOCKED_ACCOUNT_DB)
        _LOCKED_ACCOUNT_DB = None


def _sigterm_handler(signum: int, frame) -> None:
    """Handle SIGTERM by releasing the lock and exiting immediately.

    sys.exit() is avoided because it can deadlock: deltachat-rpc-server may
    already be dead (OOM, crash, or systemd stopping the cgroup without
    KillMode=process), causing IOTransport.close() to hang forever waiting
    for a JSON-RPC response that will never arrive.  os._exit() bypasses that
    path; the subprocess stdin pipe closes on exit, so deltachat-rpc-server
    exits via EOF even if still alive.

    SIGINT is left at its Python default (raise KeyboardInterrupt), which the
    run_bot loop catches and returns from cleanly, allowing IOTransport.close()
    to run and atexit to release the lock.
    """
    log.info("Received SIGTERM — releasing lock and exiting")
    _atexit_cleanup()
    os._exit(0)


# Release account lock on exit paths
# - SIGINT (KeyboardInterrupt) and normal exit invoke atexit
# - SIGTERM needs an explicit handler (installed in main) to invoke same atexit cleanup
atexit.register(_atexit_cleanup)


def _get_version() -> str:
    try:
        from importlib.metadata import version

        return version("dcagent")
    except Exception:
        return "unknown"


class AgentError(Exception):
    """Fatal user-facing error — logged and exits with code 1."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _accounts_dir(config_dir: str) -> str:
    os.makedirs(config_dir, exist_ok=True)
    return os.path.join(config_dir, "accounts")


def _get_dcagent_lock_file(account_db: str) -> str:
    """Get path to dcagent's own lock file for this account.

    The lock lives in the config dir, not the core accounts dir: the core
    refuses to start when DC_ACCOUNTS_PATH is non-empty.
    """
    os.makedirs(account_db, exist_ok=True)
    return os.path.join(account_db, ".dcagent.lock")


def _remove_dcagent_lock(account_db: str) -> None:
    """Remove lock file."""
    lock_file = _get_dcagent_lock_file(account_db)
    try:
        os.remove(lock_file)
    except OSError:
        pass  # Lock file removal failure is not fatal


# Retries guard the window between O_EXCL creation and writing the PID, when
# another process may read an empty file.
_LOCK_READ_RETRIES = 3
_LOCK_READ_DELAY = 0.01
# Bounded retries when removing a stale/corrupt lock and recreating it.
_LOCK_ACQUIRE_ATTEMPTS = 5


def _read_lock_pid(lock_file: str) -> Optional[int]:
    """Read a positive PID from lock_file, retrying transient read failures."""
    for attempt in range(_LOCK_READ_RETRIES):
        try:
            with open(lock_file) as f:
                pid = int(f.read().strip())
        except (ValueError, OSError):
            pass
        else:
            if pid > 0:
                return pid
        if attempt + 1 < _LOCK_READ_RETRIES:
            time.sleep(_LOCK_READ_DELAY)
    return None


def _acquire_dcagent_lock(account_db: str) -> Optional[str]:
    """Atomically acquire the lock file for account_db.

    Returns None when this process acquired the lock, or the lock file path
    when another live process holds it. Stale or corrupt lock files are
    removed and acquisition is retried a bounded number of times.
    """
    lock_file = _get_dcagent_lock_file(account_db)
    for _ in range(_LOCK_ACQUIRE_ATTEMPTS):
        try:
            fd = os.open(lock_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pid = _read_lock_pid(lock_file)
            if pid is None:
                log.warning("Removing unreadable lock file %s", lock_file)
                _remove_dcagent_lock(account_db)
                continue
            try:
                os.kill(pid, 0)  # signal 0: existence check only
            except ProcessLookupError:
                log.warning("Removing stale lock file (PID %s no longer exists)", pid)
                _remove_dcagent_lock(account_db)
                continue
            except PermissionError:
                pass  # process exists but is owned by another user
            return lock_file
        except OSError as exc:
            log.warning("Cannot create lock file %s: %s", lock_file, exc)
            return None
        try:
            os.write(fd, str(os.getpid()).encode())
        except OSError as exc:
            log.warning("Cannot write PID to lock file %s: %s", lock_file, exc)
        finally:
            os.close(fd)
        return None
    log.warning("Could not acquire lock file %s after %d attempts", lock_file, _LOCK_ACQUIRE_ATTEMPTS)
    return lock_file


def _get_account(rpc: Rpc) -> int:
    accounts = rpc.get_all_account_ids()
    if not accounts:
        log.warning("no Delta Chat account registered; use `dcagent init ADDR` to register one")
        raise AgentError("No accounts configured. Run 'init' first.")
    return accounts[0]


def _ensure_configured(rpc: Rpc, accid: int) -> None:
    if not rpc.is_configured(accid):
        log.warning("Delta Chat account not configured; use `dcagent init ADDR`")
        raise AgentError("Account not configured. Run 'init' first.")


def get_addrs(rpc: Rpc, accid: int) -> list:
    return [p["addr"] for p in rpc.list_transports(accid)]


# Cache for managed chat lists. The lists are written only through the
# _add_*_chat() helpers below and the /leave handler, both of which invalidate
# the cache. The TTL bounds staleness if the config is edited externally.
_CHAT_LIST_CACHE_TTL = 5.0
_CHAT_LIST_CACHE: dict[tuple[int, str], tuple[float, list[int]]] = {}


def _parse_int_list(raw: str | None) -> list[int]:
    """Parse comma/whitespace-separated integers, skipping invalid tokens."""
    values: list[int] = []
    for token in (raw or "").replace(",", " ").split():
        try:
            values.append(int(token))
        except ValueError:
            log.warning("Ignoring invalid integer token %r", token)
    return values


def _get_cached_chats(rpc: Rpc, accid: int, key: str) -> list[int]:
    """Return a copy of the cached chat list for key, reading it when stale."""
    now = time.monotonic()
    cached = _CHAT_LIST_CACHE.get((accid, key))
    if cached is not None and now - cached[0] < _CHAT_LIST_CACHE_TTL:
        return list(cached[1])
    raw = rpc.get_config(accid, key) or ""
    chats = _parse_int_list(raw)
    _CHAT_LIST_CACHE[(accid, key)] = (now, chats)
    return list(chats)


def _invalidate_chat_cache(accid: int, key: str | None = None) -> None:
    """Drop cached chat list(s) for an account."""
    if key is None:
        for cache_key in [k for k in _CHAT_LIST_CACHE if k[0] == accid]:
            del _CHAT_LIST_CACHE[cache_key]
    else:
        _CHAT_LIST_CACHE.pop((accid, key), None)


def _get_or_create_admin_chat(rpc: Rpc, accid: int) -> int:
    """Return the first admin chat, creating a new group if none exist."""
    chats = _get_admin_chats(rpc, accid)
    if chats:
        return chats[0]
    displayname = rpc.get_config(accid, "displayname") or "Bot"
    chatid = rpc.create_group_chat(accid, f"{displayname} admins", True)
    _add_admin_chat(rpc, accid, chatid)
    return chatid


def _get_admin_chats(rpc: Rpc, accid: int) -> list[int]:
    return _get_cached_chats(rpc, accid, "ui.admin_chats")


def _add_admin_chat(rpc: Rpc, accid: int, chat_id: int) -> None:
    chats = _get_admin_chats(rpc, accid)
    if chat_id not in chats:
        chats.append(chat_id)
    rpc.set_config(accid, "ui.admin_chats", ",".join(str(c) for c in chats))
    _invalidate_chat_cache(accid, "ui.admin_chats")
    _invalidate_admin_roster(accid)


def _get_alert_chats(rpc: Rpc, accid: int) -> list[int]:
    return _get_cached_chats(rpc, accid, "ui.alert_chats")


def _get_alert_targets(rpc: Rpc, accid: int) -> list[int]:
    """Return chats that receive alerts: configured alert chats, else the first admin chat."""
    alert_chats = _get_alert_chats(rpc, accid)
    if alert_chats:
        return alert_chats
    return _get_admin_chats(rpc, accid)[:1]


def _add_alert_chat(rpc: Rpc, accid: int, chat_id: int) -> None:
    chats = _get_alert_chats(rpc, accid)
    if chat_id not in chats:
        chats.append(chat_id)
    rpc.set_config(accid, "ui.alert_chats", ",".join(str(c) for c in chats))
    _invalidate_chat_cache(accid, "ui.alert_chats")


def _get_or_create_alert_chat(rpc: Rpc, accid: int) -> int:
    """Return the first alert chat, creating a new group if none exist."""
    chats = _get_alert_chats(rpc, accid)
    if chats:
        return chats[0]
    displayname = rpc.get_config(accid, "displayname") or "Bot"
    chatid = rpc.create_group_chat(accid, f"{displayname} alerts", True)
    _add_alert_chat(rpc, accid, chatid)
    return chatid


def _get_heartbeat_chats(rpc: Rpc, accid: int) -> list[int]:
    return _get_cached_chats(rpc, accid, "ui.heartbeat_chats")


def _add_heartbeat_chat(rpc: Rpc, accid: int, chat_id: int) -> None:
    chats = _get_heartbeat_chats(rpc, accid)
    if chat_id not in chats:
        chats.append(chat_id)
    rpc.set_config(accid, "ui.heartbeat_chats", ",".join(str(c) for c in chats))
    _invalidate_chat_cache(accid, "ui.heartbeat_chats")


def _get_or_create_heartbeat_chat(rpc: Rpc, accid: int) -> int:
    """Return the first heartbeat chat, creating a new group if none exist."""
    chats = _get_heartbeat_chats(rpc, accid)
    if chats:
        return chats[0]
    displayname = rpc.get_config(accid, "displayname") or "Bot"
    chatid = rpc.create_group_chat(accid, f"{displayname} heartbeat", True)
    _add_heartbeat_chat(rpc, accid, chatid)
    return chatid


def _normalize_addr(addr: str) -> str:
    return (addr or "").strip().lower()


def _parse_admin_contacts(raw: str | None) -> set[int]:
    return {cid for cid in _parse_int_list(raw) if cid > SpecialContactId.LAST_SPECIAL}


def _stored_admin_contacts(rpc: Rpc, accid: int) -> set[int]:
    try:
        return _parse_admin_contacts(rpc.get_config(accid, _ADMIN_CONTACTS_KEY))
    except JsonRpcError:
        return set()


def _group_member_state(rpc: Rpc, accid: int, chat_id: int) -> tuple[str, list[int]]:
    try:
        full = rpc.get_full_chat_by_id(accid, chat_id)
    except JsonRpcError as exc:
        log.warning("Cannot read chat #%d: %s", chat_id, exc)
        return ("error", [])
    if getattr(full, "chat_type", None) != ChatType.GROUP:
        return ("invalid", [])
    if not getattr(full, "self_in_group", False):
        return ("invalid", [])
    if not getattr(full, "can_send", False):
        return ("invalid", [])
    ids = getattr(full, "contact_ids", None) or []
    return ("writable", [cid for cid in ids if cid > SpecialContactId.LAST_SPECIAL])


def _refresh_admin_roster(rpc: Rpc, accid: int, force: bool = False) -> set[int]:
    now = time.monotonic()
    cached = _ADMIN_ROSTER_CACHE.get(accid)
    if not force and cached is not None and now - cached[0] < _ADMIN_ROSTER_TTL:
        return set(cached[1])
    contacts: set[int] = set()
    had_error = False
    try:
        for chat_id in _get_admin_chats(rpc, accid):
            state, member_ids = _group_member_state(rpc, accid, chat_id)
            if state == "error":
                had_error = True
                break
            if state != "writable":
                continue
            contacts.update(member_ids)
        if had_error:
            log.warning("Admin roster refresh aborted due to chat read error; keeping previous roster")
            stored = _stored_admin_contacts(rpc, accid)
            return set(cached[1]) if cached is not None else stored
        stored = _stored_admin_contacts(rpc, accid)
        if contacts != stored:
            try:
                rpc.set_config(accid, _ADMIN_CONTACTS_KEY, ",".join(str(c) for c in sorted(contacts)))
            except JsonRpcError as exc:
                log.warning("Cannot persist admin roster: %s", exc)
        _ADMIN_ROSTER_CACHE[accid] = (now, frozenset(contacts))
        return contacts
    except Exception as exc:
        log.warning("Admin roster refresh failed: %s", exc)
        stored = _stored_admin_contacts(rpc, accid)
        return set(cached[1]) if cached is not None else stored


def _invalidate_admin_roster(accid: int) -> None:
    _ADMIN_ROSTER_CACHE.pop(accid, None)


def _get_admin_roster(rpc: Rpc, accid: int) -> set[int]:
    try:
        return _refresh_admin_roster(rpc, accid)
    except Exception as exc:
        log.warning("Admin roster unavailable: %s", exc)
        return _stored_admin_contacts(rpc, accid)


def _is_admin_sender(rpc: Rpc, accid: int, from_id) -> bool:
    if not isinstance(from_id, int) or from_id <= SpecialContactId.LAST_SPECIAL:
        return False
    try:
        roster = _get_admin_roster(rpc, accid)
    except Exception as exc:
        log.warning("Admin roster check failed: %s", exc)
        roster = _stored_admin_contacts(rpc, accid)
    return from_id in roster


def _is_authorized_admin(rpc: Rpc, accid: int, chat_id: int, from_id) -> bool:
    try:
        if chat_id not in _get_admin_chats(rpc, accid):
            return False
    except Exception as exc:
        log.warning("Cannot read admin chats for authorization: %s", exc)
        return False
    return _is_admin_sender(rpc, accid, from_id)


def _is_group_member(rpc: Rpc, accid: int, chat_id: int, from_id) -> bool:
    state, member_ids = _group_member_state(rpc, accid, chat_id)
    if state != "writable":
        return False
    if not isinstance(from_id, int) or from_id <= SpecialContactId.LAST_SPECIAL:
        return False
    return from_id in member_ids


def _ensure_group_chat(rpc: Rpc, accid: int, chat_id: int) -> None:
    state, _ = _group_member_state(rpc, accid, chat_id)
    if state != "writable":
        raise AgentError(f"Chat#{chat_id} is not a writable group; use a private group instead")


# A freshly joined group can briefly report can_send=False / self_in_group=False
# before the core updates its membership state.
_GROUP_CHAT_RETRY_ATTEMPTS = 10
_GROUP_CHAT_RETRY_DELAY = 0.5


def _ensure_group_chat_eventually(rpc: Rpc, accid: int, chat_id: int) -> None:
    """Call _ensure_group_chat, retrying while the group is transiently not writable."""
    for attempt in range(1, _GROUP_CHAT_RETRY_ATTEMPTS + 1):
        try:
            _ensure_group_chat(rpc, accid, chat_id)
            return
        except AgentError:
            if attempt >= _GROUP_CHAT_RETRY_ATTEMPTS:
                raise
            log.debug(
                "Chat#%d not writable yet (attempt %d/%d); retrying",
                chat_id,
                attempt,
                _GROUP_CHAT_RETRY_ATTEMPTS,
            )
            time.sleep(_GROUP_CHAT_RETRY_DELAY)


# SecureJoin progress forwarded from the event-loop hook to the waiter thread.
_SECUREJOIN_PROGRESS: "queue.Queue[int]" = queue.Queue(maxsize=8)
_SECUREJOIN_BUSY = threading.Lock()


def _securejoin(rpc: Rpc, accid: int, invite: str) -> int:
    """Perform a SecureJoin handshake and return the resulting chat ID."""
    rpc.start_io(accid)
    chat_id = rpc.secure_join(accid, invite)
    log.info("SecureJoin initiated (chat_id=%s), waiting for handshake…", chat_id)

    deadline = time.monotonic() + _JOIN_TIMEOUT
    while time.monotonic() < deadline:
        raw = rpc.get_next_event()
        ev = CoreEvent(raw.event)
        if ev.kind == EventType.SECUREJOIN_JOINER_PROGRESS:
            log.debug("SecureJoin progress: %d%%", ev.progress // 10)
            if ev.progress == 1000:
                _ensure_group_chat_eventually(rpc, accid, chat_id)
                return chat_id
            if ev.progress == 0:
                raise AgentError("SecureJoin failed or was cancelled")
    raise AgentError(f"SecureJoin timed out after {_JOIN_TIMEOUT}s")


def _on_securejoin_progress(bot: Bot, accid: int, event) -> None:
    """Event-loop hook forwarding SecureJoin progress to the waiter thread."""
    if event.kind != EventType.SECUREJOIN_JOINER_PROGRESS:
        return
    try:
        _SECUREJOIN_PROGRESS.put_nowait(event.progress)
    except queue.Full:
        log.debug("SecureJoin progress queue full; dropping progress %s", event.progress)


def _drain_securejoin_progress() -> None:
    """Discard progress values left over from a previous SecureJoin."""
    while True:
        try:
            _SECUREJOIN_PROGRESS.get_nowait()
        except queue.Empty:
            return


def _await_securejoin(chat_id: int, on_done) -> None:
    """Wait for progress events and invoke on_done(chat_id, error)."""
    deadline = time.monotonic() + _JOIN_TIMEOUT
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                on_done(None, AgentError(f"SecureJoin timed out after {_JOIN_TIMEOUT}s"))
                return
            try:
                progress = _SECUREJOIN_PROGRESS.get(timeout=remaining)
            except queue.Empty:
                on_done(None, AgentError(f"SecureJoin timed out after {_JOIN_TIMEOUT}s"))
                return
            log.debug("SecureJoin progress: %d%%", progress // 10)
            if progress == 1000:
                on_done(chat_id, None)
                return
            if progress == 0:
                on_done(None, AgentError("SecureJoin failed or was cancelled"))
                return
    finally:
        _SECUREJOIN_BUSY.release()


def _securejoin_async(rpc: Rpc, accid: int, invite: str, on_done) -> int:
    """Start a SecureJoin and report completion on a daemon waiter thread.

    The event loop remains the only get_next_event() consumer; progress
    events reach the waiter via _on_securejoin_progress and _SECUREJOIN_PROGRESS.
    """
    if not _SECUREJOIN_BUSY.acquire(blocking=False):
        raise AgentError("Another SecureJoin is already in progress")
    try:
        _drain_securejoin_progress()
        rpc.start_io(accid)
        chat_id = rpc.secure_join(accid, invite)
    except Exception:
        _SECUREJOIN_BUSY.release()
        raise
    log.info("SecureJoin initiated (chat_id=%s), waiting in background…", chat_id)
    threading.Thread(
        target=_await_securejoin,
        args=(chat_id, on_done),
        name="securejoin-waiter",
        daemon=True,
    ).start()
    return chat_id


def _qr_inverted() -> bool:
    """Return True when the user opted into the inverted (negative) QR style."""
    style = os.environ.get("DCAGENT_QR_BACKGROUND", "light").strip().lower()
    if style == "dark":
        return True
    if style != "light":
        log.warning("Unknown DCAGENT_QR_BACKGROUND=%r; using light", style)
    return False


def _render_qr_tty(qr: qrcode.QRCode, dark_background: bool) -> str:
    """Render compact half-blocks in standard (light background) or inverted (dark background) colors."""
    matrix = qr.get_matrix()
    rows, cols = len(matrix), len(matrix[0])
    if dark_background:
        # Negative: white data modules on a black background and quiet zone.
        lines = ["\x1b[40m\x1b[37m"]
    else:
        # Standard: black data modules on a white background and quiet zone.
        lines = ["\x1b[47m\x1b[30m"]

    for r in range(0, rows - 1, 2):
        line = []
        for c in range(cols):
            top, bottom = matrix[r][c], matrix[r + 1][c]
            if top and bottom:
                line.append("█")
            elif top:
                line.append("▀")
            elif bottom:
                line.append("▄")
            else:
                line.append(" ")
        lines.append("".join(line))
    if rows % 2:
        lines.append("".join("▀" if matrix[rows - 1][c] else " " for c in range(cols)))
    lines.append("\x1b[0m")
    return "\n".join(lines) + "\n"


def _print_invite_link(link: str) -> None:
    """Print an invite link followed by a compact terminal QR code."""
    print(link)
    qr = qrcode.QRCode()
    qr.add_data(link)
    qr.make(fit=True)
    while qr.border > 1 and len(qr.modules) + 2 * qr.border > _QR_TARGET_WIDTH:
        qr.border -= 1

    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"

    if getattr(sys.stdout, "isatty", lambda: False)():
        try:
            inverted = _qr_inverted()
            log.debug(
                "Invite QR: modules=%d border=%d columns=%d inverted=%s",
                len(qr.modules),
                qr.border,
                len(qr.modules) + 2 * qr.border,
                inverted,
            )
            text = _render_qr_tty(qr, inverted)
            text.encode(encoding)
        except (UnicodeEncodeError, LookupError):
            log.warning("Terminal encoding cannot render the QR code; skipped")
            return
        sys.stdout.write(text)
        sys.stdout.flush()
        return

    try:
        text = qr.get_ascii()
        text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        log.warning("Terminal encoding cannot render the QR code; skipped")
        return
    print(text, end="")


# ---------------------------------------------------------------------------
# Lifecycle commands
# ---------------------------------------------------------------------------


def do_init(rpc: Rpc, args: Namespace) -> None:
    """Configure a new account (there can be only one)."""
    accounts = rpc.get_all_account_ids()
    if not accounts:
        accid = rpc.add_account()
    else:
        if args.force:
            rpc.remove_account(accounts[0])
            accid = rpc.add_account()
        else:
            raise AgentError("Account is already initialized. Use init --force to re-initialize.")

    rpc.set_config(accid, "bot", "1")
    log.info("Configuring account #%d ...", accid)

    done = threading.Event()
    failed: list[str] = []

    def _watch_configure() -> None:
        while True:
            raw = rpc.get_next_event()
            ev = CoreEvent(raw.event)
            if ev.kind == EventType.CONFIGURE_PROGRESS:
                if ev.comment:
                    log.debug("%s", ev.comment)
                if ev.progress == 1000:
                    done.set()
                    break
                if ev.progress == 0:
                    failed.append(ev.comment or "Configuration failed")
                    done.set()
                    break

    t = threading.Thread(target=_watch_configure, daemon=True)
    t.start()

    try:
        if not args.password:
            rpc.add_transport_from_qr(accid, args.addr)
        else:
            rpc.add_or_update_transport(accid, {"addr": args.addr, "password": args.password})
    except JsonRpcError as exc:
        raise AgentError(f"Configuration error: {exc}") from exc

    t.join(timeout=_INIT_TIMEOUT)
    if t.is_alive():
        raise AgentError(f"Configuration timed out after {_INIT_TIMEOUT}s")

    if failed:
        raise AgentError(failed[0])

    addrs = get_addrs(rpc, accid)
    log.info("Account #%d configured: %s", accid, ", ".join(addrs))


def _get_config_output(rpc: Rpc, accid: int, key: str | None = None, value: str | None = None) -> list[str]:
    """Shared implementation for config command.

    Returns list of output lines for displaying/getting/setting configuration.
    When key is None, dumps all config keys. When key is provided, gets/sets that key.
    """
    output = []

    if key:
        # Get or set specific key
        if value is not None:
            rpc.set_config(accid, key, value)
        if key in ("addr", "configured_addr"):
            # Newer cores removed the configured_addr config key; report the
            # primary transport address instead.
            addrs = get_addrs(rpc, accid)
            result: str | None = addrs[0] if addrs else None
        else:
            result = rpc.get_config(accid, key)
        output.append(f"{key}={result!r}")
    else:
        # Dump all config keys
        keys = rpc.get_config(accid, "sys.config_keys") or ""
        for k in keys.split():
            v = rpc.get_config(accid, k)
            output.append(f"{k}={v!r}")

    return output


def do_config(rpc: Rpc, args: Namespace) -> None:
    """Get or set account configuration values."""
    accid = _get_account(rpc)

    try:
        lines = _get_config_output(rpc, accid, key=args.key, value=args.value)
        for line in lines:
            print(line)
    except JsonRpcError as exc:
        raise AgentError(f"Unknown configuration key: {args.key}") from exc


def do_admin(rpc: Rpc, args: Namespace) -> None:
    """Print the admin-group invite link and QR code, or join an existing one via SecureJoin.

    Without an invite argument: prints the invite link and a QR code for this bot's admin group
    (keep secret — anyone who joins becomes admin).

    With an invite argument: joins the admin channel identified by the SecureJoin
    invite link and stores it as this bot's admin chat.
    """
    accid = _get_account(rpc)
    _ensure_configured(rpc, accid)

    if not args.invite:
        chatid = _get_or_create_admin_chat(rpc, accid)
        _print_invite_link(rpc.get_chat_securejoin_qr_code(accid, chatid))
        return

    chat_id = _securejoin(rpc, accid, args.invite)
    _add_admin_chat(rpc, accid, chat_id)
    log.info("Joined admin channel (chat_id=%s)", chat_id)


def do_alert(rpc: Rpc, args: Namespace) -> None:
    """Print the alert-chat invite link and QR code, or join an existing one via SecureJoin.

    Without an invite argument: prints the invite link and a QR code for this bot's alert chat.

    With an invite argument: joins the alert chat identified by the SecureJoin
    invite link and stores it as this bot's alert chat.
    """
    accid = _get_account(rpc)
    _ensure_configured(rpc, accid)

    if not args.invite:
        chatid = _get_or_create_alert_chat(rpc, accid)
        _print_invite_link(rpc.get_chat_securejoin_qr_code(accid, chatid))
        return

    chat_id = _securejoin(rpc, accid, args.invite)
    _add_alert_chat(rpc, accid, chat_id)
    log.info("Joined alert chat (chat_id=%s)", chat_id)


def do_heartbeat(rpc: Rpc, args: Namespace) -> None:
    """Print the heartbeat-chat invite link and QR code, or join an existing one via SecureJoin.

    Without an invite argument: prints the invite link and a QR code for this bot's heartbeat chat.

    With an invite argument: joins the heartbeat chat identified by the SecureJoin
    invite link and stores it as this bot's heartbeat chat.
    """
    accid = _get_account(rpc)
    _ensure_configured(rpc, accid)

    if not args.invite:
        chatid = _get_or_create_heartbeat_chat(rpc, accid)
        _print_invite_link(rpc.get_chat_securejoin_qr_code(accid, chatid))
        return

    chat_id = _securejoin(rpc, accid, args.invite)
    _add_heartbeat_chat(rpc, accid, chat_id)
    log.info("Joined heartbeat chat (chat_id=%s)", chat_id)


def do_serve(rpc: Rpc, args: Namespace) -> None:
    """Start the bot event loop."""
    accid = _get_account(rpc)
    _ensure_configured(rpc, accid)

    # Limit downloads (bytes; 0 = unlimited). The bot only needs small text
    # messages, so a low default prevents large attachments from being fetched.
    rpc.set_config(accid, "download_limit", str(args.download_limit))

    run_bot(
        rpc,
        accid,
        args.listen_socket,
        args.heartbeat,
        args.testmode,
    )


# ---------------------------------------------------------------------------
# run_bot — default implementation (no handlers, no socket listener).
# Override by assigning dcagent.bot.run_bot = your_function before main().
# agent.py does this automatically when imported.
# ---------------------------------------------------------------------------


def run_bot(
    rpc: Rpc,
    accid: int,
    listen_socket: str = "",
    heartbeat_interval: int = 60,
    testmode: bool = False,
) -> None:
    """Minimal bot: bare event loop with no message handlers."""
    addrs = get_addrs(rpc, accid)
    log.info("Listening at: %s", ", ".join(addrs))
    bot = Bot(rpc, [], logger=log)
    while True:
        try:
            bot.run_forever(accid)
        except KeyboardInterrupt:
            return
        except Exception as exc:
            log.exception("Event loop error: %s", exc)
            time.sleep(5)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> ArgumentParser:
    parser = ArgumentParser(
        APP_NAME,
        description="Delta Chat monitoring bot: heartbeat, alerts, and a local command socket.",
        formatter_class=lambda prog: __import__("argparse").RawDescriptionHelpFormatter(prog),
    )

    parser.add_argument("-v", "--version", action="version", version=f"%(prog)s {_get_version()}")
    parser.add_argument(
        "--account-db",
        "-c",
        metavar="PATH",
        default=os.environ.get("DCAGENT_ACCOUNT_DB", user_config_dir(APP_NAME)),
        help="account database folder (default: %(default)s, env: DCAGENT_ACCOUNT_DB)",
    )
    parser.add_argument(
        "--log-file",
        "-l",
        metavar="PATH",
        default=os.environ.get("DCAGENT_LOG_FILE"),
        help="also write logs to this file (env: DCAGENT_LOG_FILE)",
    )
    parser.add_argument(
        "--log-level",
        metavar="LEVEL",
        default=os.environ.get("DCAGENT_LOG_LEVEL", "info"),
        choices=["debug", "info", "warning", "error"],
        help="log level (default: %(default)s, env: DCAGENT_LOG_LEVEL)",
    )

    sub = parser.add_subparsers(title="subcommands", dest="subcommand")

    p = sub.add_parser("init", help="configure a new account")
    p.add_argument("--force", "-f", action="store_true", help="force init even if an account already exists")
    p.add_argument("addr", help="email address or DCACCOUNT URI (e.g. DCACCOUNT:https://nine.testrun.org/new)")
    p.add_argument("password", nargs="?", help="password (not needed for DCACCOUNT URIs)")

    p = sub.add_parser("config", help="get or set account attributes")
    p.add_argument("key", nargs="?", help="config key")
    p.add_argument("value", nargs="?", help="value to set")

    p = sub.add_parser("admin", help="print admin-group invite link and QR code, or join one via SecureJoin")
    p.add_argument("invite", nargs="?", metavar="INVITE", help="if given, join this admin channel via SecureJoin")

    p = sub.add_parser("alert", help="print alert-chat invite link and QR code, or join one via SecureJoin")
    p.add_argument("invite", nargs="?", metavar="INVITE", help="if given, join this alert chat via SecureJoin")

    p = sub.add_parser("heartbeat", help="print heartbeat-chat invite link and QR code, or join one via SecureJoin")
    p.add_argument("invite", nargs="?", metavar="INVITE", help="if given, join this heartbeat chat via SecureJoin")

    p = sub.add_parser("serve", help="run the bot")
    p.add_argument(
        "--listen-socket",
        metavar="PATH",
        default=os.environ.get("DCAGENT_LISTEN_SOCKET"),
        help="Unix domain socket path for external commands (env: DCAGENT_LISTEN_SOCKET)",
    )
    p.add_argument(
        "--heartbeat",
        metavar="SECONDS",
        type=int,
        default=int(os.environ.get("DCAGENT_HEARTBEAT", "60")),
        help="heartbeat interval in seconds (default: %(default)s, env: DCAGENT_HEARTBEAT)",
    )
    p.add_argument(
        "--download-limit",
        metavar="BYTES",
        type=int,
        default=int(os.environ.get("DCAGENT_DOWNLOAD_LIMIT", "10240")),
        help="maximum download size in bytes, 0 = unlimited (default: %(default)s, env: DCAGENT_DOWNLOAD_LIMIT)",
    )
    p.add_argument(
        "--testmode",
        action="store_true",
        help="enable test mode with dcmsg socket command",
    )

    return parser


def main(argv: Optional[list] = None) -> None:
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _sigterm_handler)
    parser = _build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper()),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    if args.log_file:
        fh = logging.FileHandler(args.log_file)
        fh.setLevel(getattr(logging, args.log_level.upper()))
        fh.setFormatter(
            logging.Formatter(
                "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        logging.getLogger().addHandler(fh)

    if not args.subcommand:
        parser.print_help()
        sys.exit(1)

    accounts_dir = _accounts_dir(args.account_db)
    kwargs = {} if args.log_level == "debug" else {"stderr": subprocess.DEVNULL}

    # Acquire the account lock atomically
    lock_file = _acquire_dcagent_lock(args.account_db)
    if lock_file:
        log.error("Could not acquire lock. Another dcagent process is running this account.")
        log.error("Lock file: %s", lock_file)
        sys.exit(1)

    try:
        global _LOCKED_ACCOUNT_DB
        _LOCKED_ACCOUNT_DB = args.account_db
        with IOTransport(accounts_dir=accounts_dir, **kwargs) as trans:
            rpc = Rpc(trans)
            log.debug("deltachat core %s", rpc.get_system_info().deltachat_core_version)
            dispatch = {
                "init": do_init,
                "config": do_config,
                "admin": do_admin,
                "alert": do_alert,
                "heartbeat": do_heartbeat,
                "serve": do_serve,
            }
            dispatch[args.subcommand](rpc, args)
    except AgentError as exc:
        log.error("%s", exc)
        sys.exit(1)

    sys.exit(0)  # trigger atexit handler for final cleanup


if __name__ == "__main__":
    main()
