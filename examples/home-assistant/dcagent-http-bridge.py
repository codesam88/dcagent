#!/usr/bin/env python3
"""dcagent HTTP to Unix socket bridge

Use this if your monitoring application expects an HTTP / REST interface
instead of talking to the dcagent Unix socket directly.

Listens on 127.0.0.1 by default and translates HTTP requests into single-line
commands sent to the dcagent Unix domain socket.

Environment:
  DCAGENT_HTTP_BRIDGE_TOKEN_FILE   File containing the bearer token (preferred; mode 0600)
  DCAGENT_HTTP_BRIDGE_TOKEN        Bearer token inline (avoid - visible in ps)
  DCAGENT_HTTP_BRIDGE_PORT         Listen port (default 8099)
  DCAGENT_HTTP_BRIDGE_HOST         Listen host (default 127.0.0.1)
  DCAGENT_LISTEN_SOCKET            dcagent Unix socket (default /run/dcagent/dcagent.sock)
"""

import argparse
import hmac
import json
import logging
import os
import re
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

log = logging.getLogger("dcagent.http_bridge")
# Keep test/import output quiet; main() configures real logging to stderr.
log.addHandler(logging.NullHandler())

CATEGORY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
MAX_LEN = 500
MAX_KEY_LEN = 64
MAX_BODY_BYTES = 8192
MAX_RATE_KEYS = 1000
RATE_LIMIT_SECONDS = 5.0
SOCKET_TIMEOUT = 5.0

SOCKET_PATH = os.environ.get("DCAGENT_LISTEN_SOCKET", "/run/dcagent/dcagent.sock")
HOST = os.environ.get("DCAGENT_HTTP_BRIDGE_HOST", "127.0.0.1")
PORT = int(os.environ.get("DCAGENT_HTTP_BRIDGE_PORT", "8099"))
TOKEN = os.environ.get("DCAGENT_HTTP_BRIDGE_TOKEN", "")
TOKEN_FILE = os.environ.get("DCAGENT_HTTP_BRIDGE_TOKEN_FILE", "")


def _read_token_file(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


class RateLimiter:
    def __init__(self, window=RATE_LIMIT_SECONDS, max_keys=MAX_RATE_KEYS):
        self.window = window
        self.max_keys = max_keys
        self._last = {}
        self._lock = threading.Lock()

    def allow(self, key):
        now = time.monotonic()
        with self._lock:
            last = self._last.get(key, 0.0)
            if now - last < self.window:
                return False
            self._last[key] = now
            if len(self._last) > self.max_keys:
                # Evict the oldest half so a flood of distinct keys cannot
                # grow the dict without bound.
                for old in sorted(self._last, key=self._last.get)[: max(1, self.max_keys // 2)]:
                    del self._last[old]
            return True


_RATE_LIMITER = RateLimiter()


def valid_category(value):
    if not isinstance(value, str):
        return False
    return bool(CATEGORY_RE.match(value))


def valid_message(value):
    if value is None:
        value = ""
    if not isinstance(value, str):
        return False, ""
    value = value.strip()
    if "\n" in value or "\r" in value:
        return False, ""
    if len(value) > MAX_LEN:
        return False, ""
    return True, value


def valid_key(value):
    if not isinstance(value, str):
        return False
    value = value.strip()
    if not value or len(value) > MAX_KEY_LEN:
        return False
    if any(c.isspace() for c in value):
        return False
    if "\n" in value or "\r" in value:
        return False
    return True


def valid_value(value):
    if value is None:
        value = ""
    if not isinstance(value, str):
        return False, ""
    value = value.strip()
    if "\n" in value or "\r" in value:
        return False, ""
    if len(value) > MAX_LEN:
        return False, ""
    return True, value


def check_bearer(auth_header, token):
    if not token:
        return False
    if not auth_header:
        return False
    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    supplied = parts[1].strip()
    return hmac.compare_digest(supplied, token)


def _actual_write_socket(socket_path, line, timeout=SOCKET_TIMEOUT):
    """Send one command line to the dcagent Unix socket and check the reply."""
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except OSError:
        return False
    try:
        sock.settimeout(timeout)
        sock.connect(socket_path)
        sock.sendall((line + "\nquit\n").encode("utf-8"))
        data = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
            if b"ok: goodbye" in data:
                break
        return data.startswith(b"ok:")
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


# Mutable writer slot so tests can override.
SOCKET_WRITER = _actual_write_socket


def write_socket(socket_path, line):
    """Send a command line to the dcagent socket; return True on an ok reply."""
    return bool(SOCKET_WRITER(socket_path, line))


def _json_response(handler, status, payload):
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _read_json(handler):
    """Read a bounded JSON body.

    Returns the parsed dict, {} when there is no body, or None when the body
    is invalid or larger than MAX_BODY_BYTES (caller responds 400). An
    oversized or unparseable length means the body framing cannot be trusted,
    so the connection is closed after the error response.
    """
    raw_length = handler.headers.get("Content-Length") or "0"
    try:
        length = int(str(raw_length).strip())
    except (TypeError, ValueError):
        handler.close_connection = True
        return None
    if length < 0:
        handler.close_connection = True
        return None
    if length == 0:
        return {}
    if length > MAX_BODY_BYTES:
        handler.close_connection = True
        return None
    raw = handler.rfile.read(length)
    try:
        return json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None


def _client(handler):
    host, port = handler.client_address[:2]
    return "{}:{}".format(host, port)


class HAHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        # Quiet by default; uncomment for debugging.
        pass

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            _json_response(self, 200, {"status": "ok"})
            return
        _json_response(self, 404, {"error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        token = globals().get("TOKEN", "")
        # Allow token override via env at runtime.
        token = os.environ.get("DCAGENT_HTTP_BRIDGE_TOKEN", token)
        tf = os.environ.get("DCAGENT_HTTP_BRIDGE_TOKEN_FILE", "")
        if tf:
            ft = _read_token_file(tf)
            if ft:
                token = ft
        # Also support --token-file via module global
        tf2 = globals().get("TOKEN_FILE", "")
        if tf2:
            ft = _read_token_file(tf2)
            if ft:
                token = ft

        if not check_bearer(self.headers.get("Authorization", ""), token):
            log.warning("unauthorized %s %s from %s", self.command, parsed.path, _client(self))
            _json_response(self, 401, {"error": "unauthorized"})
            return

        if parsed.path == "/alert":
            data = _read_json(self)
            if data is None:
                log.warning("invalid JSON body to %s from %s", parsed.path, _client(self))
                _json_response(self, 400, {"error": "invalid json"})
                return
            category = data.get("category", "")
            message = data.get("message", "")
            if not valid_category(category):
                log.warning("invalid category in %s request from %s", parsed.path, _client(self))
                _json_response(self, 400, {"error": "invalid category"})
                return
            ok, message = valid_message(message)
            if not ok:
                log.warning("invalid message in %s request from %s", parsed.path, _client(self))
                _json_response(self, 400, {"error": "invalid message"})
                return
            if not _RATE_LIMITER.allow(category):
                log.info("rate limited alert category %s from %s", category, _client(self))
                _json_response(self, 429, {"error": "rate limited"})
                return
            if message == "":
                line = "alert {}".format(category)
            else:
                line = "alert {} {}".format(category, message)
            if not write_socket(SOCKET_PATH, line):
                log.error(
                    "socket write to %s failed for %s from %s",
                    SOCKET_PATH,
                    parsed.path,
                    _client(self),
                )
                _json_response(self, 503, {"error": "socket write failed"})
                return
            _json_response(self, 200, {"status": "ok"})

        elif parsed.path == "/status":
            data = _read_json(self)
            if data is None:
                log.warning("invalid JSON body to %s from %s", parsed.path, _client(self))
                _json_response(self, 400, {"error": "invalid json"})
                return
            key = data.get("key", "")
            value = data.get("value", "")
            if not valid_key(key):
                log.warning("invalid status key in %s request from %s", parsed.path, _client(self))
                _json_response(self, 400, {"error": "invalid key"})
                return
            ok, value = valid_value(value)
            if not ok:
                log.warning("invalid status value in %s request from %s", parsed.path, _client(self))
                _json_response(self, 400, {"error": "invalid value"})
                return
            if not _RATE_LIMITER.allow("status:" + key):
                log.info("rate limited status key %s from %s", key, _client(self))
                _json_response(self, 429, {"error": "rate limited"})
                return
            line = "status {} {}".format(key, value)
            if not write_socket(SOCKET_PATH, line):
                log.error(
                    "socket write to %s failed for %s from %s",
                    SOCKET_PATH,
                    parsed.path,
                    _client(self),
                )
                _json_response(self, 503, {"error": "socket write failed"})
                return
            _json_response(self, 200, {"status": "ok"})

        else:
            log.debug("unknown path %s from %s", parsed.path, _client(self))
            _json_response(self, 404, {"error": "not found"})


def _configure_logging():
    """Send structured logs to stderr so journald can capture them."""
    level_name = os.environ.get("DCAGENT_HTTP_BRIDGE_LOG_LEVEL", "info").upper()
    logging.basicConfig(
        level=getattr(logging, level_name, logging.INFO),
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def main():
    global TOKEN, PORT, HOST, SOCKET_PATH, TOKEN_FILE
    _configure_logging()
    parser = argparse.ArgumentParser(description="dcagent HTTP bridge")
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--socket", default=SOCKET_PATH)
    parser.add_argument("--token-file", default=os.environ.get("DCAGENT_HTTP_BRIDGE_TOKEN_FILE", ""))
    parser.add_argument("--token", default=os.environ.get("DCAGENT_HTTP_BRIDGE_TOKEN", ""))
    args = parser.parse_args()

    HOST = args.host
    PORT = args.port
    SOCKET_PATH = args.socket
    TOKEN_FILE = args.token_file
    if args.token:
        TOKEN = args.token
    if args.token_file:
        ft = _read_token_file(args.token_file)
        if ft:
            TOKEN = ft
    if not TOKEN:
        TOKEN = os.environ.get("DCAGENT_HTTP_BRIDGE_TOKEN", "")

    # Safety: never bind to a non-loopback address.
    if HOST not in ("127.0.0.1", "localhost", "::1"):
        log.error("refusing to bind to non-loopback address: %s", HOST)
        sys.exit(2)

    # Expose globals for tests/overrides.
    globals()["TOKEN"] = TOKEN
    globals()["PORT"] = PORT
    globals()["HOST"] = HOST
    globals()["SOCKET_PATH"] = SOCKET_PATH
    globals()["TOKEN_FILE"] = TOKEN_FILE

    httpd = ThreadingHTTPServer((HOST, PORT), HAHandler)
    log.info("dcagent HTTP bridge listening on %s:%s -> %s", HOST, PORT, SOCKET_PATH)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
