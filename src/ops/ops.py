#!/usr/bin/env python3
"""/ops: service list, log streams and console commands for the remote admin panel.

The contract is the "/ops" section of docs/api.md (issue #4); the panel is built
against it, so status codes and shapes there are not negotiable here.

Docker is reached only through the read-only socket proxy, for logs and running
state. Consoles go through mc-server-runner's websocket on each game server,
never through Docker -- that is what lets the proxy refuse every POST.
"""
import codecs
import datetime
import hmac
import http.client
import json
import os
import queue
import re
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

TOKEN = os.environ["OPS_TOKEN"]
DOCKER = os.environ["DOCKER_URL"]
DOCKER_HOST = urllib.parse.urlsplit(DOCKER).netloc
PROJECT = os.environ["COMPOSE_PROJECT"]
WS_PASSWORD = os.environ["CONSOLE_WEBSOCKET_PASSWORD"]
# mc-server-runner rejects a request whose Origin is not on its allow list,
# and a MISSING Origin counts as not on it. So ops sends this fixed one and
# every console server allows exactly it (WEBSOCKET_ALLOWED_ORIGINS in
# compose.yml), which keeps the check on instead of disabling it.
WS_ORIGIN = "http://ops"
QUIET_SECONDS = 0.75
CAP_SECONDS = 5.0
MAX_BODY = 64 * 1024


def load_allowlist(path):
    """{service: {"console": bool}}, in file order. Refuses anything else.

    Fails at startup rather than serving a half-understood list: a typo of
    `consle` read as "no console" would silently drop a server's console.
    """
    with open(path) as f:
        data = json.load(f)
    if not isinstance(data, dict):
        sys.exit(f"{path}: must be an object of service name -> {{\"console\": bool}}")
    for name, spec in data.items():
        if not isinstance(spec, dict) or set(spec) != {"console"} or not isinstance(spec["console"], bool):
            sys.exit(f"{path}: '{name}' must be exactly {{\"console\": true|false}}, got {spec!r}")
    return data


ALLOWLIST = load_allowlist(os.environ.get("ALLOWLIST", "/allowlist.json"))


def docker_json(path):
    with urllib.request.urlopen(f"{DOCKER}{path}", timeout=10) as resp:
        return json.load(resp)


def containers():
    """This project's service containers, by compose service name.

    One-off `docker compose run` containers carry the same service label, so
    they are filtered out; otherwise one could stand in for the real service.
    """
    filters = json.dumps({"label": [f"com.docker.compose.project={PROJECT}", "com.docker.compose.oneoff=False"]})
    found = {}
    for c in docker_json("/containers/json?all=1&filters=" + urllib.parse.quote(filters)):
        found[c["Labels"].get("com.docker.compose.service")] = c
    return found


# Docker's RFC 3339 timestamp, then one space, then the line. Docker trims
# trailing zeros from the fraction, so it may be short or missing entirely.
TIMESTAMPED = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?Z ?(.*)", re.S)
HEARTBEAT_SECONDS = 15
# Terminal escape sequences (CSI: colours, cursor moves). Measured: MCHPRS's
# tracing output and itzg's init helpers colour their lines even without a
# TTY, and the panel prints text raw.
ESCAPES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def clean(text):
    return ESCAPES.sub("", text).rstrip("\r")


def log_line(stream, raw):
    """One Docker log line -> (resume key, the contract's log line object)."""
    m = TIMESTAMPED.fullmatch(raw)
    if not m:  # never seen; kept so one odd line cannot kill a stream
        return None, {"timestamp": "1970-01-01T00:00:00.000Z", "stream": stream, "text": clean(raw)}
    secs, frac, text = m.groups()
    frac = (frac or "").ljust(9, "0")
    line = {"timestamp": f"{secs}.{frac[:3]}Z", "stream": stream, "text": clean(text)}
    return (secs, int(frac)), line


def read_docker_log(conn, tty, out):
    """Push (stream, raw line) from one Docker logs response onto `out`, then None.

    Without a TTY the body is Docker's multiplexed format: an 8-byte header
    (stream type, 3 pad bytes, big-endian length) before each payload. With
    one it is the raw terminal stream, which is all stdout.
    """
    try:
        resp = conn.getresponse()
        if resp.status != 200:  # an error body is not log frames
            print(f"docker logs: HTTP {resp.status}", file=sys.stderr)
            return
        partial = {"stdout": "", "stderr": ""}
        # Per stream, so a multibyte character split across reads survives.
        decoders = {k: codecs.getincrementaldecoder("utf-8")("replace") for k in partial}
        while True:
            if tty:
                stream, payload = "stdout", resp.read1(65536)
                if not payload:
                    break
            else:
                header = resp.read(8)
                if len(header) < 8:
                    break
                kind, size = struct.unpack(">BxxxI", header)
                stream, payload = ("stderr" if kind == 2 else "stdout"), resp.read(size)
                if len(payload) < size:
                    break
            *lines, partial[stream] = (partial[stream] + decoders[stream].decode(payload)).split("\n")
            for raw in lines:
                out.put((stream, raw))
        for stream, raw in partial.items():
            if raw:
                out.put((stream, raw))
    except (OSError, http.client.HTTPException):
        pass  # upstream cut, or shut down by stream_logs because the client left
    finally:
        out.put(None)


def retrying(attempt, tries=10):
    """attempt(), retried for ~10 s while the socket proxy is unreachable --
    long enough to ride out a restart of it, short enough to give up."""
    for i in range(tries):
        try:
            return attempt()
        except urllib.error.HTTPError:
            raise  # an answer, e.g. 404 for a removed container: retrying cannot change it
        except OSError:
            if i == tries - 1:
                raise
            time.sleep(1)


def open_logs(cid, query):
    def attempt():
        conn = http.client.HTTPConnection(DOCKER_HOST, timeout=None)
        conn.request("GET", f"/containers/{cid}/logs?{query}")
        return conn
    return retrying(attempt)


def still_running(cid):
    return retrying(lambda: docker_json(f"/containers/{cid}/json"))["State"]["Status"] == "running"


def stream_logs(handler, cid, tail):
    """Write the container's log as SSE until it ends or the client leaves.

    The socket proxy's HAProxy closes a follow request after 10 minutes of
    silence. A quiet service is normal, so a stream that ends while the
    container still runs is resumed from the last line's timestamp, skipping
    what was already sent, rather than ending -- the panel's EventSource would
    reconnect anyway, but would re-request the whole tail and show it twice.
    """
    tty = docker_json(f"/containers/{cid}/json")["Config"]["Tty"]
    query = f"stdout=1&stderr=1&timestamps=1&follow=1&tail={tail}"
    last = None  # newest timestamp sent so far
    resumed_from = None  # set only on a resumed connection
    while True:
        conn = open_logs(cid, query)
        lines = queue.Queue()
        threading.Thread(target=read_docker_log, args=(conn, tty, lines), daemon=True).start()
        try:
            while True:
                try:
                    item = lines.get(timeout=HEARTBEAT_SECONDS)
                except queue.Empty:
                    # An SSE comment: keeps Cloudflare from idling the stream
                    # out, and is how a vanished client gets noticed.
                    handler.wfile.write(b": keepalive\n\n")
                    handler.wfile.flush()
                    continue
                if item is None:
                    break
                key, line = log_line(*item)
                # Dedupe only what a resume replays. Docker's stdout and stderr
                # copiers can interleave slightly out of timestamp order, so a
                # check against `last` on every line would drop real lines.
                # shortcut: a distinct line with the exact same nanosecond as
                # the resume point is dropped too; key on line content if that
                # ever matters.
                if resumed_from and key and key <= resumed_from:
                    continue
                if key and (last is None or key > last):
                    last = key
                handler.wfile.write(f"data: {json.dumps(line, separators=(',', ':'))}\n\n".encode())
                handler.wfile.flush()
        finally:
            try:
                conn.sock.shutdown(socket.SHUT_RDWR)  # unblocks the reader thread
            except (OSError, AttributeError):
                pass
            conn.close()
        if last is None or not still_running(cid):
            return
        resumed_from = last
        secs, nanos = last
        epoch = int(datetime.datetime.fromisoformat(secs + "+00:00").timestamp())
        query = f"stdout=1&stderr=1&timestamps=1&follow=1&since={epoch}.{nanos:09d}"


class ConsoleUnavailable(Exception):
    """The server is running, but its console websocket would not take the command."""


def run_command(service, command):
    """Send one command to `service`'s console; the log lines that followed.

    Collects until QUIET_SECONDS pass with nothing new, or CAP_SECONDS in all.
    Websocket messages carry no timestamp, so each line is stamped on arrival,
    and a message is a raw write from the server, not a line, so they are
    re-split on newlines.
    """
    def stamp(stream, text):
        now = datetime.datetime.now(datetime.timezone.utc)
        return {"timestamp": now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z",
                "stream": stream, "text": clean(text)}

    lines, partial = [], {"stdout": "", "stderr": ""}
    try:
        with connect(f"ws://{service}:80/console", origin=WS_ORIGIN, open_timeout=5,
                     subprotocols=["mc-server-runner-ws-v1", WS_PASSWORD]) as ws:
            ws.recv(timeout=5)  # the logHistory replay, always sent first: not this command's output
            ws.send(json.dumps({"type": "stdin", "data": command}))
            deadline = time.monotonic() + CAP_SECONDS
            while (left := deadline - time.monotonic()) > 0:
                try:
                    msg = json.loads(ws.recv(timeout=min(QUIET_SECONDS, left)))
                except TimeoutError:
                    break
                except ValueError:
                    continue  # not JSON: not output we can attribute
                stream = msg.get("type") if isinstance(msg, dict) else None
                if stream in partial and isinstance(msg.get("data"), str):
                    *done, partial[stream] = (partial[stream] + msg.get("data", "")).split("\n")
                    lines += [stamp(stream, t) for t in done]
    except (OSError, TimeoutError, WebSocketException) as exc:
        raise ConsoleUnavailable(f"{type(exc).__name__}: {exc}") from exc
    return lines + [stamp(s, t) for s, t in partial.items() if t]


class Handler(BaseHTTPRequestHandler):
    # Bounds every socket read and write, so a client that sends a short body
    # or stops reading a log stream frees its thread instead of holding it.
    timeout = 60

    def send_json(self, status, body):
        data = json.dumps(body, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def authorized(self):
        given = self.headers.get("Authorization", "")
        return hmac.compare_digest(given.encode(), f"Bearer {TOKEN}".encode())

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/health":
            return self.send_json(200, {"ok": True})
        if not self.authorized():
            return self.send_json(401, {"error": "missing or wrong token"})
        if path == "/ops/services":
            running = {name: c["State"] == "running" for name, c in containers().items()}
            return self.send_json(
                200,
                [{"name": n, "console": s["console"], "running": running.get(n, False)} for n, s in ALLOWLIST.items()],
            )
        m = re.fullmatch(r"/ops/logs/([^/]+)", path)
        if m:
            return self.logs(urllib.parse.unquote(m.group(1)))
        return self.send_json(404, {"error": "not found"})

    def logs(self, name):
        if name not in ALLOWLIST:
            return self.send_json(404, {"error": "service not allowed"})
        tail = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("tail", ["100"])[0]
        if not re.fullmatch(r"[0-9]+", tail):  # not isdigit(): that accepts '²', which int() rejects
            return self.send_json(400, {"error": "tail must be a whole number"})
        container = containers().get(name)
        if not container:
            return self.send_json(409, {"error": "no container for this service"})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            stream_logs(self, container["Id"], int(tail))
        except (BrokenPipeError, ConnectionResetError):
            pass  # the client left; nothing to tell it
        except (OSError, http.client.HTTPException) as exc:
            # Headers are already sent, so no status can be changed now: end
            # the stream, which the panel's EventSource treats as a drop.
            print(f"logs {name}: {type(exc).__name__}: {exc}", file=sys.stderr)

    def do_POST(self):
        if not self.authorized():
            return self.send_json(401, {"error": "missing or wrong token"})
        m = re.fullmatch(r"/ops/console/([^/]+)", urllib.parse.urlsplit(self.path).path)
        if not m:
            return self.send_json(404, {"error": "not found"})
        name = urllib.parse.unquote(m.group(1))
        if not ALLOWLIST.get(name, {}).get("console"):
            return self.send_json(404, {"error": "service has no console here"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if not 0 < length <= MAX_BODY:
            return self.send_json(400, {"error": "missing or oversized body"})
        try:
            command = json.loads(self.rfile.read(length)).get("command")
        except (ValueError, AttributeError):
            command = None
        # A newline would smuggle a second command onto the console.
        if not isinstance(command, str) or not command.strip() or "\n" in command or "\r" in command:
            return self.send_json(400, {"error": "command must be one non-empty line"})
        container = containers().get(name)
        if not container or container["State"] != "running":
            return self.send_json(409, {"error": "not running"})
        try:
            return self.send_json(200, run_command(name, command))
        except ConsoleUnavailable as exc:
            print(f"console {name}: {exc}", file=sys.stderr)
            return self.send_json(502, {"error": "console unavailable"})


if __name__ == "__main__":
    server = ThreadingHTTPServer(("", 8080), Handler)
    server.daemon_threads = True
    print(f"ops listening on :8080, {len(ALLOWLIST)} allowlisted services")
    server.serve_forever()
