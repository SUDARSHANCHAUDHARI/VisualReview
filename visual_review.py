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
import fcntl
import json
import math
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin

TOOL_NAME = "VisualReview"
FORMAT_VERSION = 1
PAGES_FILE = "pages.json"
FEEDBACK_FILE = "feedback.json"
DRAFT_FILE = "draft.json"  # marks not yet sent, so a closed tab or a restarted serve loses nothing
MAX_DRAFT_BYTES = 8 * 1024 * 1024  # a draft carries marks and text only, no images
ANNOTATOR_FILE = Path(__file__).resolve().parent / "annotator.html"
MAX_BODY_BYTES = 256 * 1024 * 1024  # annotated full-page PNGs travel as base64
MAX_PAGES = 64
ANNOTATION_TYPES = ("point", "box", "move")
RESULT_STATUSES = ("fixed", "not_fixed")
CHROME_CANDIDATES = (
    "/Applications/Google Chrome Beta.app/Contents/MacOS/Google Chrome Beta",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)
MAX_FULL_HEIGHT = 16000  # px; longer pages are cut off so the annotator stays usable
LOAD_TIMEOUT = 30  # s to wait for a page's load event before shooting it anyway
CHROME_HANDED_OFF = 21  # Chrome's exit code when it passed its arguments to an instance already using the profile
QUIT_KEYS = "Cmd+Q" if sys.platform == "darwin" else "Ctrl+Shift+Q"
MAX_ELEMENTS = 5000  # per page, in elements.json
MAX_TARGETS = 3  # elements listed per mark in feedback.json

# Runs in the page before the shot. Lists visible elements with their box in document pixels and
# a short CSS selector anchored on an id or data-testid where there is one; class names that look
# generated (hashes, CSS-in-JS prefixes) are left out so the selector can be found in the source.
ELEMENTS_JS = r"""
(() => {
  const skip = new Set(['script', 'style', 'meta', 'link', 'noscript', 'template', 'br']);
  // BEM names (card__title) stay; CSS-module names (Card_title__a1B2c) carry a hash with a digit.
  const stable = c => !/\d{3,}|^css-|^sc-|^jsx-|__[\w-]*\d/.test(c);
  const sameTagIndex = node => {  // 1-based :nth-of-type index, 0 when the tag is unique among siblings
    let before = 0, after = false;
    for (let s = node.previousElementSibling; s; s = s.previousElementSibling) if (s.tagName === node.tagName) before++;
    for (let s = node.nextElementSibling; s && !after; s = s.nextElementSibling) after = s.tagName === node.tagName;
    return before || after ? before + 1 : 0;
  };
  const attr = (el, name) => el.getAttribute(name) || '';
  const quote = v => '"' + v.replace(/["\\]/g, '\\$&') + '"';
  function selector(el) {
    const parts = [];
    for (let node = el; node && node.nodeType === 1 && parts.length < 5; node = node.parentElement) {
      if (node.id) { parts.unshift('#' + CSS.escape(node.id)); break; }
      const testId = attr(node, 'data-testid');
      if (testId) { parts.unshift('[data-testid=' + quote(testId) + ']'); break; }
      let part = node.tagName.toLowerCase();
      const classes = [...node.classList].filter(stable).slice(0, 2);
      if (classes.length) part += '.' + classes.map(c => CSS.escape(c)).join('.');
      const index = sameTagIndex(node);
      if (index) part += ':nth-of-type(' + index + ')';
      parts.unshift(part);
      if (node === document.body) break;
    }
    return parts.join(' > ');
  }
  const elements = [];
  for (const el of document.body ? document.body.querySelectorAll('*') : []) {
    const tag = el.tagName.toLowerCase();
    if (skip.has(tag)) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    // Also hides children of an opacity:0 or visibility:hidden ancestor (a closed menu).
    if (el.checkVisibility && !el.checkVisibility({opacityProperty: true, visibilityProperty: true, contentVisibilityAuto: true})) continue;
    const raw = (el.innerText || '') || attr(el, 'aria-label') || attr(el, 'alt') || attr(el, 'placeholder') || attr(el, 'title');
    // Cut by character (Array.from), not UTF-16 unit, so an emoji is never split in half.
    const text = Array.from(raw.slice(0, 400).trim().replace(/\s+/g, ' ')).slice(0, 80).join('');
    elements.push({tag, selector: selector(el), text,
                   rect: {x: r.left + scrollX, y: r.top + scrollY, w: r.width, h: r.height}});
    if (elements.length >= 20000) return {scroll: {x: scrollX, y: scrollY}, elements, truncated: true};
  }
  return {scroll: {x: scrollX, y: scrollY}, elements, truncated: false};
})()
"""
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


def _results(raw: Any, field: str) -> dict[int, str]:
    """The user's verdicts on last round's marks: mark number -> fixed / not_fixed."""
    if raw in (None, []):
        return {}
    if not isinstance(raw, list):
        raise ReviewError(f"{field} must be a list")
    out: dict[int, str] = {}
    for j, item in enumerate(raw):
        n = item.get("n") if isinstance(item, dict) else None
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            raise ReviewError(f"{field}[{j}].n must be a mark number")
        if item.get("status") not in RESULT_STATUSES:
            raise ReviewError(f"{field}[{j}].status must be one of {', '.join(RESULT_STATUSES)}")
        out[n] = item["status"]
    return out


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


def build_feedback(pages_doc: dict[str, Any], payload: Any, now: str | None = None,
                   elements_for: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None,
                   previous_for: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Validate what the annotator posted and turn it into feedback.json plus annotated PNGs.

    Only pages that carry a comment or an annotation are listed in full; the rest go in
    untouched_pages by id, so the agent does not load images nobody commented on.
    With `elements_for` (page -> its element map), each mark gets the page elements it points at.
    With `previous_for` (page -> last round's shot and marks), the user's fixed / not fixed verdicts
    on those marks are listed under previous_round.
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
        results = _results(raw.get("previous_results"), f"pages[{i}].previous_results")
        if not notes and not page_comment and not results:
            continue
        page = known[page_id]
        previous_round = None
        if results:
            prev = previous_for(page) if previous_for else None
            old = {note["n"]: note for note in (prev or {}).get("annotations", [])}
            unknown = sorted(set(results) - set(old))
            if unknown:
                raise ReviewError(f"pages[{i}].previous_results names mark {unknown[0]}, which last round does not have")
            previous_round = {"round": prev["round"], "results": [
                # rect / to come along so a not-fixed move can be redone without its old screenshot
                {**{k: old[n][k] for k in ("n", "type", "rect", "to", "comment") if k in old[n]}, "status": results[n]}
                for n in sorted(results)]}
        elements = elements_for(page) if elements_for and notes else []
        if elements:
            for note in notes:
                note["targets"] = match_elements(note, elements)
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
        if previous_round:
            entry["previous_round"] = previous_round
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


def build_draft(pages_doc: dict[str, Any], payload: Any) -> dict[str, Any]:
    """Validate the annotator's unsent marks. Same checks as feedback; pages with nothing are dropped."""
    if not isinstance(payload, dict):
        raise ReviewError("draft must be a JSON object")
    known = {page["id"] for page in pages_doc.get("pages", [])}
    posted = payload.get("pages", [])
    if not isinstance(posted, list):
        raise ReviewError("pages must be a list")
    pages: list[dict[str, Any]] = []
    for i, raw in enumerate(posted):
        if not isinstance(raw, dict) or raw.get("id") not in known:
            raise ReviewError(f"pages[{i}] has an unknown page id")
        notes_raw = raw.get("annotations", [])
        if not isinstance(notes_raw, list):
            raise ReviewError(f"pages[{i}].annotations must be a list")
        notes = [_annotation(note, j, f"pages[{i}]") for j, note in enumerate(notes_raw)]
        page_comment = _text(raw.get("page_comment"), f"pages[{i}].page_comment")
        results = _results(raw.get("previous_results"), f"pages[{i}].previous_results")
        if notes or page_comment or results:
            pages.append({"id": raw["id"], "page_comment": page_comment, "annotations": notes,
                          "previous_results": [{"n": n, "status": st} for n, st in sorted(results.items())]})
    return {"round": pages_doc.get("round", 1), "set_comment": _text(payload.get("set_comment"), "set_comment"), "pages": pages}


def current_draft(pages_doc: dict[str, Any], draft: dict[str, Any] | None) -> dict[str, Any]:
    """The saved draft if it belongs to this round (marks on older shots no longer fit), else {}."""
    if not draft or draft.get("round") != pages_doc.get("round", 1):
        return {}
    return draft


MAX_ROUND_LOOKBACK = 100  # archives searched for a page's latest review


def _round_number(value: Any, default: int) -> int:
    """A round from pages.json, which may have been edited: a positive whole number, else `default`."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 1:
        return default
    return int(value)


def choose_previous(page_id: str, shot_round: int, current_round: int,
                    feedback_of: Callable[[int], dict[str, Any] | None]) -> int | None:
    """The round in which the user last reviewed the page's current shot, or None if they never did.

    The shot was taken in `shot_round`; it was on screen in every round from then to `current_round`.
    The newest of those whose feedback lists the page holds the marks to judge after a re-capture.
    """
    lowest = max(shot_round, current_round - MAX_ROUND_LOOKBACK)
    for round_number in range(current_round, lowest - 1, -1):
        doc = feedback_of(round_number) or {}
        pages = doc.get("pages")
        if isinstance(pages, list) and any(isinstance(p, dict) and p.get("id") == page_id for p in pages):
            return round_number
    return None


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
        page = dict(page, round=doc["round"])  # the round this shot belongs to
        if page["id"] in index:
            doc["pages"][index[page["id"]]] = page
        else:
            index[page["id"]] = len(doc["pages"])
            doc["pages"].append(page)
    if len(doc["pages"]) > MAX_PAGES:
        raise ReviewError(f"a review holds at most {MAX_PAGES} pages")
    return doc


# ---------------------------------------------------------------- element map


def _area(r: dict[str, float]) -> float:
    return r["w"] * r["h"]


def _overlap(a: dict[str, float], b: dict[str, float]) -> float:
    w = min(a["x"] + a["w"], b["x"] + b["w"]) - max(a["x"], b["x"])
    h = min(a["y"] + a["h"], b["y"] + b["h"]) - max(a["y"], b["y"])
    return max(0.0, w) * max(0.0, h)


def _clean(value: Any) -> str:
    """Page text as valid UTF-8: a lone surrogate (half an emoji) would make JSON writing fail."""
    return str(value).encode("utf-8", "replace").decode("utf-8")


def shot_elements(found: Any, offset: tuple[float, float], shot: tuple[int, int]) -> list[dict[str, Any]]:
    """Turn what ELEMENTS_JS returned into elements in screenshot pixels, keeping those inside the shot."""
    if not isinstance(found, list):
        return []
    ox, oy = offset
    frame = {"x": 0.0, "y": 0.0, "w": float(shot[0]), "h": float(shot[1])}
    out: list[dict[str, Any]] = []
    for item in found:
        try:
            r = item["rect"]
            rect = {"x": round(float(r["x"]) - ox, 1), "y": round(float(r["y"]) - oy, 1),
                    "w": round(float(r["w"]), 1), "h": round(float(r["h"]), 1)}
            entry = {"selector": _clean(item["selector"]), "tag": _clean(item["tag"]), "text": _clean(item.get("text", "")), "rect": rect}
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if all(math.isfinite(v) for v in rect.values()) and _overlap(rect, frame) > 0:
            out.append(entry)
            if len(out) >= MAX_ELEMENTS:
                break
    return out


def match_elements(note: dict[str, Any], elements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Up to MAX_TARGETS page elements a mark points at, best first.

    point: the smallest elements that contain the spot. box and move (its starting box): the
    elements whose box best matches the mark's (intersection over union of at least 0.1).
    """
    r = note["rect"]
    if note["type"] == "point":
        hits = [e for e in elements
                if e["rect"]["x"] <= r["x"] <= e["rect"]["x"] + e["rect"]["w"]
                and e["rect"]["y"] <= r["y"] <= e["rect"]["y"] + e["rect"]["h"]]
        ranked = sorted(hits, key=lambda e: _area(e["rect"]))
    else:
        scored = []
        for e in elements:
            inter = _overlap(r, e["rect"])
            union = _area(r) + _area(e["rect"]) - inter
            if inter > 0 and union > 0 and inter / union >= 0.1:
                scored.append((inter / union, e))
        ranked = [e for _, e in sorted(scored, key=lambda t: (-t[0], _area(t[1]["rect"])))]
    return ranked[:MAX_TARGETS]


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


class DevToolsPipe:
    """Chrome's --remote-debugging-pipe transport: NUL-separated JSON messages on two pipes.

    Only this process holds the pipe ends, so nothing else on the machine can drive the browser.
    """

    def __init__(self, read_fd: int, write_fd: int):
        self.read_fd = read_fd
        self.write_fd = write_fd
        self.buf = bytearray()

    def send(self, message: dict[str, Any]) -> None:
        data = memoryview(json.dumps(message).encode("utf-8") + b"\0")
        try:
            while data:
                data = data[os.write(self.write_fd, data):]
        except BrokenPipeError as exc:
            raise ReviewError("Chrome closed the DevTools pipe (it exited)") from exc

    def recv(self, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        end = self.buf.find(b"\0")
        while end < 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.read_fd], [], [], remaining)[0]:
                raise DevToolsTimeout("no reply")
            chunk = os.read(self.read_fd, 1 << 20)
            if not chunk:
                raise ReviewError("Chrome closed the DevTools pipe (it exited)")
            searched = len(self.buf)  # only scan the new bytes; screenshots can be tens of MB
            self.buf += chunk
            end = self.buf.find(b"\0", searched)
        raw = bytes(self.buf[:end])
        del self.buf[:end + 1]
        return json.loads(raw)

    def close(self) -> None:
        for fd in (self.read_fd, self.write_fd):
            try:
                os.close(fd)
            except OSError:
                pass


class DevTools:
    """Chrome DevTools Protocol calls. With a session id set, calls go to that page."""

    def __init__(self, transport: Any):
        self.transport = transport
        self.session: str | None = None
        self.next_id = 0
        self.events: list[dict[str, Any]] = []

    def _message(self, deadline: float, waiting_for: str) -> dict[str, Any]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DevToolsTimeout(f"timed out waiting for {waiting_for}")
        try:
            return self.transport.recv(remaining)
        except DevToolsTimeout as exc:
            raise DevToolsTimeout(f"timed out waiting for {waiting_for}") from exc

    def call(self, method: str, timeout: float = 60, **params: Any) -> dict[str, Any]:
        self.next_id += 1
        call_id = self.next_id
        message: dict[str, Any] = {"id": call_id, "method": method, "params": params}
        if self.session:
            message["sessionId"] = self.session
        self.transport.send(message)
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
    """A headless Chrome driven over a private DevTools pipe.

    With `saved_profile` (a folder made by the login command) Chrome reuses its cookies and the
    folder is kept; otherwise a throwaway profile is used and removed on exit.
    """

    def __init__(self, binary: str, saved_profile: Path | None = None):
        self.proc: subprocess.Popen[bytes] | None = None
        self.pipe: DevToolsPipe | None = None
        self.saved_profile = saved_profile
        self.profile = str(saved_profile) if saved_profile else tempfile.mkdtemp(prefix="visual-review-chrome-")
        try:
            to_chrome_r, to_chrome_w = os.pipe()
            from_chrome_r, from_chrome_w = os.pipe()
            self.pipe = DevToolsPipe(from_chrome_r, to_chrome_w)  # our ends; closed by close()
            # Chrome's ends move to fd >= 10 (close-on-exec), clear of stdio and of fds 3/4, so the
            # child's stdio setup cannot overwrite them and dup2 below never copies an fd onto itself.
            chrome_read = fcntl.fcntl(to_chrome_r, fcntl.F_DUPFD_CLOEXEC, 10)
            os.close(to_chrome_r)
            chrome_write = fcntl.fcntl(from_chrome_w, fcntl.F_DUPFD_CLOEXEC, 10)
            os.close(from_chrome_w)

            def wire_pipes() -> None:  # runs in the child: Chrome reads fd 3 and writes fd 4
                os.dup2(chrome_read, 3, inheritable=True)
                os.dup2(chrome_write, 4, inheritable=True)

            args = [binary, "--headless=new", "--hide-scrollbars", "--remote-debugging-pipe",
                    f"--user-data-dir={self.profile}", "--no-first-run", "--no-default-browser-check", "about:blank"]
            try:
                # close_fds stays off so fds 3 and 4 survive exec. Fds Python opened are
                # non-inheritable (PEP 446); an fd this process inherited inheritable at startup
                # would also reach Chrome, which exits as soon as the pipe closes.
                self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                             close_fds=False, preexec_fn=wire_pipes)
            finally:
                os.close(chrome_read)
                os.close(chrome_write)
        except BaseException:
            self.close()
            raise

    def page(self) -> DevTools:
        """Attach to a fresh page target and return a DevTools bound to it."""
        assert self.pipe is not None
        tools = DevTools(self.pipe)
        try:
            target = tools.call("Target.createTarget", timeout=20, url="about:blank")["targetId"]
        except DevToolsTimeout as exc:
            raise ReviewError("Chrome did not answer on its DevTools pipe within 20s") from exc
        except ReviewError as exc:
            if self.saved_profile:  # Chrome hands a profile that is already open to that window and exits
                raise ReviewError(f"Chrome could not open profile {self.saved_profile} ({exc}); if the login "
                                  f"window is still open, quit that Chrome ({QUIT_KEYS}) and retry") from exc
            raise
        tools.session = tools.call("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
        tools.call("Page.enable")
        return tools

    def close(self) -> None:
        if self.pipe is not None:
            self.pipe.close()
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if not self.saved_profile:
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


def page_elements(tools: DevTools, url: str) -> tuple[Any, tuple[float, float]]:
    """Run ELEMENTS_JS; returns (raw elements, scroll offset). A page that breaks it gets no element map."""
    try:
        reply = tools.call("Runtime.evaluate", timeout=30, expression=ELEMENTS_JS, returnByValue=True)
        if "exceptionDetails" in reply:
            raise ReviewError(reply["exceptionDetails"].get("text", "script error"))
        value = reply["result"]["value"]
        if value.get("truncated"):
            print(f"warning: {url} has too many elements; the element map covers only the first 20000", file=sys.stderr)
        return value["elements"], (float(value["scroll"]["x"]), float(value["scroll"]["y"]))
    except (ReviewError, KeyError, TypeError, ValueError) as exc:
        print(f"warning: no element map for {url}: {exc}", file=sys.stderr)
        return [], (0.0, 0.0)


def screenshot(tools: DevTools, url: str, out: Path, size: tuple[int, int], wait_ms: int, full_page: bool) -> list[dict[str, Any]]:
    """Load `url` in the page at the given viewport, write a PNG to `out` (a fresh staging path)
    and return the page's visible elements in screenshot pixels."""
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
    found, scroll = page_elements(tools, url)
    params: dict[str, Any] = {"format": "png"}
    if full_page:
        shot_height = full_page_height(tools.call("Page.getLayoutMetrics"), height)
        params.update(captureBeyondViewport=True, clip={"x": 0, "y": 0, "width": width, "height": shot_height, "scale": 1})
    data = base64.b64decode(tools.call("Page.captureScreenshot", timeout=120, **params)["data"])
    shot = png_size(data)
    out.write_bytes(data)
    # A full-page shot starts at the top of the document; a viewport shot shows what is scrolled into view.
    elements = shot_elements(found, (0.0, 0.0) if full_page else scroll, shot)
    if len(elements) >= MAX_ELEMENTS:
        print(f"warning: element map for {url} stops at {MAX_ELEMENTS} elements; marks lower down may get no targets", file=sys.stderr)
    return elements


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
    profile = Path(args.profile).expanduser().resolve() if args.profile else None
    if profile is not None and not (profile / "Local State").is_file():
        # Any other folder would silently become a new, signed-out profile.
        raise ReviewError(f"{profile} is not a Chrome profile; create it with the login command first")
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
    with tempfile.TemporaryDirectory(prefix="shots-", dir=out_dir) as staging, Chrome(chrome, profile) as browser:
        tools = browser.page()
        for route, url in targets:
            page_id = page_id_for(route)
            image = f"{page_id}.png"
            print(f"capture {url} -> {image}", file=sys.stderr)
            shot = Path(staging) / image
            elements = screenshot(tools, url, shot, size, args.wait, args.full_page)
            width, height = png_size(shot.read_bytes())
            page = {"id": page_id, "name": route, "url": url, "image": image, "width": width, "height": height}
            if elements:
                page["elements"] = f"{page_id}.elements.json"
                write_json(Path(staging) / page["elements"], {"page": page_id, "elements": elements})
            captured.append(page)
        old_pages = {p["id"]: p for p in (existing or {}).get("pages", [])}
        rotate: set[str] = set()
        if existing is not None:
            existing_round = _round_number(existing.get("round"), 1)

            def feedback_of(round_number: int) -> dict[str, Any] | None:  # this round's feedback, live or archived
                name = FEEDBACK_FILE if round_number == existing_round else f"feedback-round-{round_number}.json"
                try:
                    return load_json(out_dir / name)
                except ReviewError:
                    return None

            for page in captured:  # for the before/after view: the shot the user last reviewed
                old = old_pages.get(page["id"])
                if old is None:
                    continue
                kept = old.get("previous")
                choice = choose_previous(page["id"], _round_number(old.get("round"), existing_round), existing_round, feedback_of)
                if choice is not None and (out_dir / old["image"]).is_file():
                    page["previous"] = {"image": f"{page['id']}.prev.png", "round": choice,
                                        "width": old["width"], "height": old["height"]}
                    rotate.add(page["id"])
                elif isinstance(kept, dict) and kept.get("image") == f"{page['id']}.prev.png" and (out_dir / kept["image"]).is_file():
                    page["previous"] = kept  # this shot was never reviewed: keep comparing with the one that was
        doc = merge_pages(existing, captured, base_url, size)
        captured_ids = {page["id"] for page in captured}
        for page in doc["pages"]:
            if page["id"] not in captured_ids:
                page.pop("previous", None)  # not re-shot: nothing new to compare, and its verdicts are in
        for page in captured:
            if page["id"] in rotate:
                (out_dir / old_pages[page["id"]]["image"]).replace(out_dir / page["previous"]["image"])
            (Path(staging) / page["image"]).replace(out_dir / page["image"])
            elements_file = out_dir / f"{page['id']}.elements.json"
            if "elements" in page:
                (Path(staging) / page["elements"]).replace(elements_file)
            else:
                elements_file.unlink(missing_ok=True)  # describes the old shot
            (out_dir / f"{page['id']}.annotated.png").unlink(missing_ok=True)  # marks drawn on the old shot

    previous = out_dir / FEEDBACK_FILE
    if existing is not None and previous.is_file():
        previous.replace(out_dir / f"feedback-round-{existing.get('round', 1)}.json")
    write_json(out_dir / PAGES_FILE, doc)
    print(json.dumps({"dir": str(out_dir), "round": doc["round"], "pages": [p["id"] for p in captured]}))
    return EXIT_OK


def cmd_login(args: argparse.Namespace) -> int:
    """Open a normal Chrome window on a saved profile so the user can sign in once."""
    profile = Path(args.profile).expanduser().resolve()
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)  # holds session cookies: owner only
    chrome = find_chrome()
    print(f"Sign in in the Chrome window that opened, then quit that Chrome ({QUIT_KEYS}).\nprofile: {profile}",
          file=sys.stderr, flush=True)
    proc = subprocess.Popen([chrome, f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check", args.url],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        proc.wait(timeout=args.timeout)
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        # Cookies set before the timeout are kept; the agent should check a capture.
        print(json.dumps({"chrome_closed": False, "profile": str(profile)}))
        return EXIT_TIMEOUT
    if proc.returncode == CHROME_HANDED_OFF:
        raise ReviewError(f"profile {profile} is already open in another Chrome; quit that Chrome and run login again")
    if proc.returncode != 0:
        raise ReviewError(f"Chrome exited with code {proc.returncode} before you could sign in")
    print(json.dumps({"chrome_closed": True, "profile": str(profile)}))
    return EXIT_OK


# ---------------------------------------------------------------- serve


class ReviewServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], review_dir: Path):
        super().__init__(address, ReviewHandler)
        self.review_dir = review_dir
        self.feedback_path: Path | None = None
        self.done = threading.Event()
        self.lock = threading.Lock()  # a late draft save must not recreate the draft after Done
        self.sent = False  # set under the lock the moment feedback is saved (done is set after replying)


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

    def _elements(self, page: dict[str, Any]) -> list[dict[str, Any]]:
        """The page's element map, or [] when it has none or the file is unreadable (marks still save)."""
        name = page.get("elements")
        if name != f"{page['id']}.elements.json":  # only the file capture wrote for this page
            return []
        try:
            doc = load_json(self.server.review_dir / name)
        except ReviewError:
            return []
        # Re-check the shape: the file sits in the review folder and may have been edited.
        return shot_elements((doc or {}).get("elements"), (0.0, 0.0), (page["width"], page["height"]))

    def _previous(self, page: dict[str, Any]) -> dict[str, Any] | None:
        """Last round's shot of this page and the marks made on it, or None (first round, missing files)."""
        prev = page.get("previous")
        if not isinstance(prev, dict) or prev.get("image") != f"{page['id']}.prev.png":
            return None
        if not (self.server.review_dir / prev["image"]).is_file():
            return None
        round_number = _round_number(prev.get("round"), 0)
        if not round_number:
            return None
        try:
            past = load_json(self.server.review_dir / f"feedback-round-{round_number}.json") or {}
            raw = next((p for p in past.get("pages", []) if isinstance(p, dict) and p.get("id") == page["id"]), {})
            notes = raw.get("annotations", [])
            # Re-check: the archive sits in the review folder and may have been edited. Numbers stay 1..N as sent.
            annotations = [_annotation(note, j, "previous") for j, note in enumerate(notes if isinstance(notes, list) else [])]
            return {"round": round_number, "image": prev["image"], "width": int(prev["width"]),
                    "height": int(prev["height"]), "annotations": annotations}
        except (ReviewError, KeyError, TypeError, ValueError, OverflowError, OSError):
            return None  # an unreadable archive costs the before view, never the review

    def do_GET(self) -> None:
        if not self._host_ok():
            self._json(403, {"error": "forbidden host"})
            return
        try:
            if self.path in ("/", "/index.html"):
                self._send(200, ANNOTATOR_FILE.read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/pages":
                self._json(200, self._pages())
            elif self.path == "/api/previous":
                found = {page["id"]: self._previous(page) for page in self._pages().get("pages", [])}
                self._json(200, {pid: prev for pid, prev in found.items() if prev})
            elif self.path == "/api/draft":
                pages = self._pages()
                try:
                    # Re-validate: a hand-edited or old-format file must not break the annotator.
                    draft = current_draft(pages, load_json(self.server.review_dir / DRAFT_FILE))
                    draft = build_draft(pages, draft) if draft else {}
                except ReviewError:
                    draft = {}  # unreadable draft: start clean rather than block the review
                self._json(200, draft)
            elif self.path.startswith("/img/"):
                name = self.path[len("/img/"):].split("?", 1)[0]
                allowed = set()
                for page in self._pages().get("pages", []):
                    allowed.add(page["image"])
                    prev = page.get("previous")  # name check only; the archive is read by /api/previous
                    if isinstance(prev, dict) and prev.get("image") == f"{page['id']}.prev.png":
                        allowed.add(prev["image"])
                if name not in allowed:
                    self._json(404, {"error": "unknown image"})
                    return
                self._send(200, (self.server.review_dir / name).read_bytes(), "image/png")
            else:
                self._json(404, {"error": "not found"})
        except (ReviewError, OSError) as exc:
            self._json(500, {"error": str(exc)})

    def do_POST(self) -> None:
        if self.path not in ("/api/feedback", "/api/draft"):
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
        limit = MAX_BODY_BYTES if self.path == "/api/feedback" else MAX_DRAFT_BYTES
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length <= 0 or length > limit:
            self._json(413, {"error": "missing or oversized body"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            with self.server.lock:
                if self.server.sent:
                    self._json(409, {"error": "feedback already submitted"})
                    return
                if self.path == "/api/draft":
                    self._save_draft(payload)
                    return
                feedback, images = build_feedback(self._pages(), payload, elements_for=self._elements, previous_for=self._previous)
                for name, data in images.items():
                    (self.server.review_dir / name).write_bytes(data)
                path = self.server.review_dir / FEEDBACK_FILE
                write_json(path, feedback)
                (self.server.review_dir / DRAFT_FILE).unlink(missing_ok=True)  # sent, so nothing is pending
                self.server.feedback_path = path
                self.server.sent = True
        except (ReviewError, json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
            self._json(400, {"error": str(exc)})
            return
        self._json(200, {"ok": True, "feedback": str(path)})
        self.server.done.set()

    def _save_draft(self, payload: Any) -> None:
        draft = build_draft(self._pages(), payload)
        path = self.server.review_dir / DRAFT_FILE
        if draft["pages"] or draft["set_comment"]:
            write_json(path, draft)
        else:
            path.unlink(missing_ok=True)  # everything was removed: nothing left to restore
        self._json(200, {"ok": True})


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
    cap.add_argument("--profile", help="signed-in Chrome profile made by the login command, for pages behind a login")
    cap.set_defaults(func=cmd_capture)

    log = sub.add_parser("login", help="open Chrome on a saved profile so you can sign in once")
    log.add_argument("--profile", required=True, help="profile folder to create or reuse, e.g. ~/.visual-review/myapp (keep it out of the repo)")
    log.add_argument("--url", required=True, help="the app's sign-in page")
    log.add_argument("--timeout", type=int, default=1800, help="seconds to wait for you to quit Chrome (default 1800)")
    log.set_defaults(func=cmd_login)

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
