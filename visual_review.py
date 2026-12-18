#!/usr/bin/env python3
"""VisualReview: screenshot a web app, mark it up in the browser, hand the marks to an AI agent.

Three steps, built for an agent loop:

  capture  Screenshot routes of a running app with headless Chrome into a review folder.
  serve    Open the annotator on 127.0.0.1. You point, box, or drag regions to new spots and
           write comments, then press Done. The server writes feedback.json and exits, so a
           waiting agent gets control back the moment you submit.
  capture  (again) Re-shoot only the pages that changed. Page ids stay the same, the round
           number goes up, and the previous feedback is archived as feedback-round-N.json.

Stdlib only. Needs Google Chrome Beta, Google Chrome or Chromium installed (override the
binary with VISUAL_REVIEW_CHROME). Drag-to-move only records where a region should go; it
does not edit the page.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

TOOL_NAME = "VisualReview"
FORMAT_VERSION = 1
PAGES_FILE = "pages.json"
FEEDBACK_FILE = "feedback.json"
ANNOTATOR_FILE = Path(__file__).resolve().parent / "annotator.html"
MAX_BODY_BYTES = 256 * 1024 * 1024  # annotated full-page PNGs travel as base64
MAX_PAGES = 64
ANNOTATION_TYPES = ("point", "box", "move")
CHROME_CANDIDATES = (
    "/Applications/Google Chrome Beta.app/Contents/MacOS/Google Chrome Beta",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)
MAX_FULL_HEIGHT = 16000  # px; longer pages are cut off so the annotator stays usable
LOAD_TIMEOUT = 30  # s to wait for a page's load event before shooting it anyway
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"  # RFC 6455 handshake constant
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
DATA_URL_PREFIX = "data:image/png;base64,"
EXIT_OK, EXIT_ERROR, EXIT_TIMEOUT = 0, 1, 2


class ReviewError(Exception):
    """A user-facing error: bad input, missing browser, unreadable folder."""


class DevToolsTimeout(ReviewError):
    """Chrome sent nothing we were waiting for before the deadline."""


# ---------------------------------------------------------------- pure helpers


def page_id_for(route: str) -> str:
    """Stable, filename-safe id for a route or URL: '/' -> 'home', '/settings/billing' -> 'settings-billing'."""
    path = re.sub(r"^[a-z]+://[^/]+", "", route.strip(), flags=re.IGNORECASE)
    path = path.split("#", 1)[0].split("?", 1)[0]
    slug = re.sub(r"[^a-z0-9]+", "-", path.lower()).strip("-")
    return slug or "home"


def parse_size(text: str) -> tuple[int, int]:
    """'1440x900' -> (1440, 900)."""
    match = re.fullmatch(r"\s*(\d{2,5})\s*[xX]\s*(\d{2,5})\s*", text)
    if not match:
        raise ReviewError(f"size must look like 1440x900, got {text!r}")
    return int(match.group(1)), int(match.group(2))


def png_size(data: bytes) -> tuple[int, int]:
    """Width and height from a PNG header."""
    if len(data) < 24 or not data.startswith(PNG_SIGNATURE) or data[12:16] != b"IHDR":
        raise ReviewError("not a PNG file")
    return struct.unpack(">II", data[16:24])


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ReviewError(f"{field} must be a number")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ReviewError(f"{field} is out of range") from exc
    if not math.isfinite(number):
        raise ReviewError(f"{field} must be a finite number")
    return round(number, 1)


def _rect(value: Any, field: str) -> dict[str, float]:
    if not isinstance(value, dict):
        raise ReviewError(f"{field} must be an object with x, y, w, h")
    rect = {k: _number(value.get(k), f"{field}.{k}") for k in ("x", "y", "w", "h")}
    if rect["w"] < 0 or rect["h"] < 0:
        raise ReviewError(f"{field} has a negative size")
    return rect


def _text(value: Any, field: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ReviewError(f"{field} must be text")
    return value.strip()


def _annotation(raw: Any, index: int, where: str) -> dict[str, Any]:
    field = f"{where}.annotations[{index}]"
    if not isinstance(raw, dict):
        raise ReviewError(f"{field} must be an object")
    kind = raw.get("type")
    if kind not in ANNOTATION_TYPES:
        raise ReviewError(f"{field}.type must be one of {', '.join(ANNOTATION_TYPES)}")
    note: dict[str, Any] = {"n": index + 1, "type": kind, "rect": _rect(raw.get("rect"), f"{field}.rect")}
    if kind == "move":
        note["to"] = _rect(raw.get("to"), f"{field}.to")
    note["comment"] = _text(raw.get("comment"), f"{field}.comment")
    return note


def _decode_png(data_url: Any, field: str) -> bytes | None:
    if data_url in (None, ""):
        return None
    if not isinstance(data_url, str) or not data_url.startswith(DATA_URL_PREFIX):
        raise ReviewError(f"{field} must be a PNG data URL")
    try:
        data = base64.b64decode(data_url[len(DATA_URL_PREFIX):], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ReviewError(f"{field} is not valid base64") from exc
    png_size(data)
    return data


def build_feedback(pages_doc: dict[str, Any], payload: Any, now: str | None = None) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Validate what the annotator posted and turn it into feedback.json plus annotated PNGs.

    Only pages that carry a comment or an annotation are listed in full; the rest go in
    untouched_pages by id, so the agent does not load images nobody commented on.
    """
    if not isinstance(payload, dict):
        raise ReviewError("feedback must be a JSON object")
    known = {page["id"]: page for page in pages_doc.get("pages", [])}
    posted = payload.get("pages", [])
    if not isinstance(posted, list):
        raise ReviewError("pages must be a list")

    reviewed: list[dict[str, Any]] = []
    images: dict[str, bytes] = {}
    seen: set[str] = set()
    for i, raw in enumerate(posted):
        if not isinstance(raw, dict) or raw.get("id") not in known:
            raise ReviewError(f"pages[{i}] has an unknown page id")
        page_id = raw["id"]
        if page_id in seen:
            raise ReviewError(f"page {page_id} is listed twice")
        seen.add(page_id)
        notes_raw = raw.get("annotations", [])
        if not isinstance(notes_raw, list):
            raise ReviewError(f"pages[{i}].annotations must be a list")
        notes = [_annotation(note, j, f"pages[{i}]") for j, note in enumerate(notes_raw)]
        page_comment = _text(raw.get("page_comment"), f"pages[{i}].page_comment")
        if not notes and not page_comment:
            continue
        page = known[page_id]
        entry = {
            "id": page_id,
            "name": page["name"],
            "url": page["url"],
            "image": page["image"],
            "annotated_image": None,
            "width": page["width"],
            "height": page["height"],
            "page_comment": page_comment,
            "annotations": notes,
        }
        png = _decode_png(raw.get("annotated_png"), f"pages[{i}].annotated_png")
        if png is not None:
            entry["annotated_image"] = f"{page_id}.annotated.png"
            images[entry["annotated_image"]] = png
        reviewed.append(entry)

    reviewed_ids = {entry["id"] for entry in reviewed}
    feedback = {
        "tool": TOOL_NAME,
        "version": FORMAT_VERSION,
        "round": pages_doc.get("round", 1),
        "submitted_at": now or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "base_url": pages_doc.get("base_url", ""),
        "set_comment": _text(payload.get("set_comment"), "set_comment"),
        "pages": reviewed,
        "untouched_pages": [pid for pid in known if pid not in reviewed_ids],
    }
    return feedback, images


def merge_pages(existing: dict[str, Any] | None, captured: list[dict[str, Any]], base_url: str, size: tuple[int, int]) -> dict[str, Any]:
    """Add or replace captured pages in pages.json, keeping order and ids. A re-capture bumps the round."""
    if existing is None:
        doc = {"tool": TOOL_NAME, "version": FORMAT_VERSION, "round": 1, "base_url": base_url, "pages": []}
    else:
        doc = dict(existing)
        doc["round"] = int(existing.get("round", 1)) + 1
        doc["pages"] = [dict(page) for page in existing.get("pages", [])]
    doc["base_url"] = base_url
    doc["size"] = list(size)
    index = {page["id"]: i for i, page in enumerate(doc["pages"])}
    for page in captured:
        if page["id"] in index:
            doc["pages"][index[page["id"]]] = page
        else:
            index[page["id"]] = len(doc["pages"])
            doc["pages"].append(page)
    if len(doc["pages"]) > MAX_PAGES:
        raise ReviewError(f"a review holds at most {MAX_PAGES} pages")
    return doc


# ---------------------------------------------------------------- capture


def find_chrome() -> str:
    override = os.environ.get("VISUAL_REVIEW_CHROME")
    if override:
        if not Path(override).is_file():
            raise ReviewError(f"VISUAL_REVIEW_CHROME points at a missing file: {override}")
        return override
    for candidate in CHROME_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    for name in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    raise ReviewError("no Chrome found; install Chrome or set VISUAL_REVIEW_CHROME")


def encode_frame(payload: bytes, opcode: int, mask: bytes) -> bytes:
    """One final, masked client WebSocket frame (RFC 6455 section 5.2)."""
    length = len(payload)
    if length < 126:
        header = struct.pack(">BB", 0x80 | opcode, 0x80 | length)
    elif length < 1 << 16:
        header = struct.pack(">BBH", 0x80 | opcode, 0x80 | 126, length)
    else:
        header = struct.pack(">BBQ", 0x80 | opcode, 0x80 | 127, length)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return header + mask + masked


class WebSocket:
    """Just enough of a WebSocket client to talk to Chrome DevTools: text messages, ping, close."""

    def __init__(self, sock: socket.socket, buffered: bytes = b""):
        self.sock = sock
        self.buf = buffered

    @classmethod
    def connect(cls, url: str, timeout: float) -> "WebSocket":
        parts = urlparse(url)
        if parts.scheme != "ws" or not parts.hostname or not parts.port:
            raise ReviewError(f"unexpected DevTools address: {url}")
        sock = socket.create_connection((parts.hostname, parts.port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            f"GET {parts.path} HTTP/1.1\r\nHost: {parts.hostname}:{parts.port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(request.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                raise ReviewError("DevTools closed the connection during the handshake")
            head += chunk
        head, _, rest = head.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        expected = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        accept = next((l.split(":", 1)[1].strip() for l in lines[1:] if l.lower().startswith("sec-websocket-accept:")), "")
        if " 101 " not in lines[0] + " " or accept != expected:
            raise ReviewError(f"DevTools refused the WebSocket upgrade: {lines[0]}")
        return cls(sock, rest)

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(max(65536, n - len(self.buf)))
            if not chunk:
                raise ReviewError("DevTools connection closed")
            self.buf += chunk
        data, self.buf = self.buf[:n], self.buf[n:]
        return data

    def _send(self, payload: bytes, opcode: int) -> None:
        self.sock.sendall(encode_frame(payload, opcode, os.urandom(4)))

    def send_text(self, text: str) -> None:
        self._send(text.encode("utf-8"), 0x1)

    def recv_text(self) -> str:
        parts: list[bytes] = []
        while True:
            first, second = self._read(2)
            fin, opcode, length = first & 0x80, first & 0x0F, second & 0x7F
            if length == 126:
                (length,) = struct.unpack(">H", self._read(2))
            elif length == 127:
                (length,) = struct.unpack(">Q", self._read(8))
            mask = self._read(4) if second & 0x80 else b""
            payload = self._read(length)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x9:
                self._send(payload, 0xA)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x8:
                raise ReviewError("DevTools closed the connection")
            parts.append(payload)
            if fin:
                return b"".join(parts).decode("utf-8")

    def close(self) -> None:
        try:
            self._send(b"", 0x8)
        except OSError:
            pass
        self.sock.close()


class DevTools:
    """Chrome DevTools Protocol calls over one page target."""

    def __init__(self, ws: WebSocket):
        self.ws = ws
        self.next_id = 0
        self.events: list[dict[str, Any]] = []

    def _message(self, deadline: float, waiting_for: str) -> dict[str, Any]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DevToolsTimeout(f"timed out waiting for {waiting_for}")
        self.ws.sock.settimeout(remaining)
        try:
            return json.loads(self.ws.recv_text())
        except socket.timeout as exc:
            raise DevToolsTimeout(f"timed out waiting for {waiting_for}") from exc

    def call(self, method: str, timeout: float = 60, **params: Any) -> dict[str, Any]:
        self.next_id += 1
        call_id = self.next_id
        self.ws.send_text(json.dumps({"id": call_id, "method": method, "params": params}))
        deadline = time.monotonic() + timeout
        while True:
            msg = self._message(deadline, f"Chrome to answer {method}")
            if msg.get("id") == call_id:
                if "error" in msg:
                    raise ReviewError(f"{method} failed: {msg['error'].get('message', msg['error'])}")
                return msg.get("result", {})
            if "method" in msg:
                self.events.append(msg)

    def wait_event(self, name: str, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            for i, event in enumerate(self.events):
                if event["method"] == name:
                    return self.events.pop(i)
            msg = self._message(deadline, name)
            if "method" in msg:
                self.events.append(msg)


class Chrome:
    """A Chrome process with a DevTools port, closed (and its temp profile removed) on exit."""

    def __init__(self, binary: str):
        self.proc: subprocess.Popen[bytes] | None = None
        self.profile = tempfile.mkdtemp(prefix="visual-review-chrome-")
        try:
            port_file = Path(self.profile) / "DevToolsActivePort"
            args = [binary, "--headless=new", "--hide-scrollbars", "--remote-debugging-port=0",
                    f"--user-data-dir={self.profile}", "--no-first-run", "--no-default-browser-check", "about:blank"]
            self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 20
            while not port_file.is_file() or not port_file.read_text().strip():
                if self.proc.poll() is not None or time.monotonic() > deadline:
                    raise ReviewError("Chrome exited or did not open a DevTools port within 20s")
                time.sleep(0.1)
            try:
                self.port = int(port_file.read_text().split()[0])
            except ValueError as exc:
                raise ReviewError("Chrome wrote an unreadable DevToolsActivePort file") from exc
        except BaseException:
            self.close()
            raise

    def page(self, timeout: float = 60) -> DevTools:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/list", timeout=10) as res:
            targets = json.load(res)
        page = next((t for t in targets if t.get("type") == "page"), None)
        if page is None:
            raise ReviewError("Chrome has no page to drive")
        tools = DevTools(WebSocket.connect(page["webSocketDebuggerUrl"], timeout))
        tools.call("Page.enable")
        return tools

    def close(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        shutil.rmtree(self.profile, ignore_errors=True)

    def __enter__(self) -> "Chrome":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def full_page_height(metrics: dict[str, Any], viewport_height: int) -> int:
    """Document height from Page.getLayoutMetrics, at least the viewport and at most MAX_FULL_HEIGHT."""
    content = metrics.get("cssContentSize") or metrics.get("contentSize") or {}
    height = math.ceil(float(content.get("height", viewport_height)))
    return max(viewport_height, min(height, MAX_FULL_HEIGHT))


def screenshot(tools: DevTools, url: str, out: Path, size: tuple[int, int], wait_ms: int, full_page: bool) -> None:
    """Load `url` in the page at the given viewport and write a PNG to `out` (a fresh staging path)."""
    width, height = size
    tools.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=False)
    tools.events.clear()
    nav = tools.call("Page.navigate", url=url)
    if nav.get("errorText"):
        raise ReviewError(f"cannot load {url}: {nav['errorText']}")
    try:
        tools.wait_event("Page.loadEventFired", timeout=LOAD_TIMEOUT)
    except DevToolsTimeout:
        # One stuck resource should not cost the review: shoot what has rendered so far.
        print(f"warning: {url} did not finish loading within {LOAD_TIMEOUT}s; shooting it as it is", file=sys.stderr)
    time.sleep(wait_ms / 1000)
    params: dict[str, Any] = {"format": "png"}
    if full_page:
        shot_height = full_page_height(tools.call("Page.getLayoutMetrics"), height)
        params.update(captureBeyondViewport=True, clip={"x": 0, "y": 0, "width": width, "height": shot_height, "scale": 1})
    data = base64.b64decode(tools.call("Page.captureScreenshot", timeout=120, **params)["data"])
    png_size(data)
    out.write_bytes(data)


def load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReviewError(f"cannot read {path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise ReviewError(f"{path} is not a JSON object")
    return doc


def write_json(path: Path, doc: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def cmd_capture(args: argparse.Namespace) -> int:
    out_dir = Path(args.dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    size = parse_size(args.size)
    existing = load_json(out_dir / PAGES_FILE)
    base_url = args.base_url or (existing or {}).get("base_url", "")
    if not args.route:
        raise ReviewError("give at least one --route")
    if args.wait < 0:
        raise ReviewError("--wait cannot be negative")
    chrome = find_chrome()

    targets: list[tuple[str, str]] = []
    for route in args.route:
        if re.match(r"^[a-z]+://", route, re.IGNORECASE):
            url = route
        elif base_url:
            url = urljoin(base_url.rstrip("/") + "/", route.lstrip("/"))
        else:
            raise ReviewError(f"route {route!r} is relative; pass --base-url")
        targets.append((route, url))

    ids: dict[str, str] = {}
    for route, _ in targets:
        page_id = page_id_for(route)
        if page_id in ids:
            raise ReviewError(f"routes {ids[page_id]!r} and {route!r} both map to page id {page_id!r}")
        ids[page_id] = route

    # Shoot everything into a staging folder first, so a failed page leaves the review untouched.
    captured: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="shots-", dir=out_dir) as staging, Chrome(chrome) as browser:
        tools = browser.page()
        for route, url in targets:
            page_id = page_id_for(route)
            image = f"{page_id}.png"
            print(f"capture {url} -> {image}", file=sys.stderr)
            shot = Path(staging) / image
            screenshot(tools, url, shot, size, args.wait, args.full_page)
            width, height = png_size(shot.read_bytes())
            captured.append({"id": page_id, "name": route, "url": url, "image": image, "width": width, "height": height})
        tools.ws.close()
        doc = merge_pages(existing, captured, base_url, size)
        for page in captured:
            (Path(staging) / page["image"]).replace(out_dir / page["image"])
            (out_dir / f"{page['id']}.annotated.png").unlink(missing_ok=True)  # marks drawn on the old shot

    previous = out_dir / FEEDBACK_FILE
    if existing is not None and previous.is_file():
        previous.replace(out_dir / f"feedback-round-{existing.get('round', 1)}.json")
    write_json(out_dir / PAGES_FILE, doc)
    print(json.dumps({"dir": str(out_dir), "round": doc["round"], "pages": [p["id"] for p in captured]}))
    return EXIT_OK


# ---------------------------------------------------------------- serve


class ReviewServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], review_dir: Path):
        super().__init__(address, ReviewHandler)
        self.review_dir = review_dir
        self.feedback_path: Path | None = None
        self.done = threading.Event()


class ReviewHandler(BaseHTTPRequestHandler):
    server: ReviewServer

    def log_message(self, fmt: str, *args: Any) -> None:  # keep stdout clean for the agent
        return

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, doc: dict[str, Any]) -> None:
        self._send(status, json.dumps(doc).encode("utf-8"), "application/json")

    def _origin(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def _host_ok(self) -> bool:
        """Refuse DNS-rebinding requests: only our own 127.0.0.1:<port> Host is served."""
        return self.headers.get("Host", "") == self._origin()[len("http://"):]

    def _pages(self) -> dict[str, Any]:
        doc = load_json(self.server.review_dir / PAGES_FILE)
        if doc is None:
            raise ReviewError(f"no {PAGES_FILE} in {self.server.review_dir}; run capture first")
        return doc

    def do_GET(self) -> None:
        if not self._host_ok():
            self._json(403, {"error": "forbidden host"})
            return
        try:
            if self.path in ("/", "/index.html"):
                self._send(200, ANNOTATOR_FILE.read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/pages":
                self._json(200, self._pages())
            elif self.path.startswith("/img/"):
                name = self.path[len("/img/"):].split("?", 1)[0]
                allowed = {page["image"] for page in self._pages().get("pages", [])}
                if name not in allowed:
                    self._json(404, {"error": "unknown image"})
                    return
                self._send(200, (self.server.review_dir / name).read_bytes(), "image/png")
            else:
                self._json(404, {"error": "not found"})
        except (ReviewError, OSError) as exc:
            self._json(500, {"error": str(exc)})

    def do_POST(self) -> None:
        if self.path != "/api/feedback":
            self._json(404, {"error": "not found"})
            return
        origin = self.headers.get("Origin")
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if not self._host_ok() or (origin is not None and origin != self._origin()) or content_type != "application/json":
            # Stops other web pages posting fake feedback (a text/plain POST skips the CORS preflight).
            self._json(403, {"error": "feedback is only accepted from the annotator page"})
            return
        if self.server.done.is_set():
            self._json(409, {"error": "feedback already submitted"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length <= 0 or length > MAX_BODY_BYTES:
            self._json(413, {"error": "missing or oversized body"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            feedback, images = build_feedback(self._pages(), payload)
            for name, data in images.items():
                (self.server.review_dir / name).write_bytes(data)
            path = self.server.review_dir / FEEDBACK_FILE
            write_json(path, feedback)
        except (ReviewError, json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
            self._json(400, {"error": str(exc)})
            return
        self.server.feedback_path = path
        self._json(200, {"ok": True, "feedback": str(path)})
        self.server.done.set()


def open_browser(url: str) -> None:
    beta = Path("/Applications/Google Chrome Beta.app")
    if sys.platform == "darwin" and beta.exists():
        subprocess.run(["open", "-a", str(beta), url], check=False)
    else:
        webbrowser.open(url)


def cmd_serve(args: argparse.Namespace) -> int:
    review_dir = Path(args.dir).resolve()
    if load_json(review_dir / PAGES_FILE) is None:
        raise ReviewError(f"no {PAGES_FILE} in {review_dir}; run capture first")
    if not ANNOTATOR_FILE.is_file():
        raise ReviewError(f"annotator page missing: {ANNOTATOR_FILE}")
    server = ReviewServer(("127.0.0.1", args.port), review_dir)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"annotator: {url}  (waiting up to {args.timeout}s for Done)", file=sys.stderr, flush=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    if not args.no_open:
        open_browser(url)
    try:
        submitted = server.done.wait(timeout=args.timeout)
    except KeyboardInterrupt:
        submitted = False
    time.sleep(0.3)  # let the browser receive its 200 before the socket closes
    server.shutdown()
    server.server_close()
    if not submitted:
        print(json.dumps({"submitted": False, "dir": str(review_dir)}))
        return EXIT_TIMEOUT
    print(json.dumps({"submitted": True, "feedback": str(server.feedback_path)}))
    return EXIT_OK


# ---------------------------------------------------------------- cli


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="visual_review.py", description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)

    cap = sub.add_parser("capture", help="screenshot routes of a running app into a review folder")
    cap.add_argument("--dir", required=True, help="review folder, e.g. .visual-review")
    cap.add_argument("--base-url", help="app origin, e.g. http://localhost:3000 (kept in pages.json)")
    cap.add_argument("--route", action="append", help="route or full URL; repeat for each page")
    cap.add_argument("--size", default="1440x900", help="viewport WIDTHxHEIGHT (default 1440x900)")
    cap.add_argument("--wait", type=int, default=1500, help="ms to wait after the page loads, before the shot (default 1500)")
    cap.add_argument("--full-page", action="store_true", help=f"shoot the whole page height (up to {MAX_FULL_HEIGHT}px), not just the viewport")
    cap.set_defaults(func=cmd_capture)

    srv = sub.add_parser("serve", help="open the annotator and wait for Done")
    srv.add_argument("--dir", required=True, help="review folder with pages.json")
    srv.add_argument("--port", type=int, default=0, help="port on 127.0.0.1 (default: any free port)")
    srv.add_argument("--timeout", type=int, default=3600, help="seconds to wait for Done (default 3600)")
    srv.add_argument("--no-open", action="store_true", help="print the URL but do not open a browser")
    srv.set_defaults(func=cmd_serve)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (ReviewError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
