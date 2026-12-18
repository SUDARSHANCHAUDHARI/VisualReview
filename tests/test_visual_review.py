#!/usr/bin/env python3
"""Unit tests for the pure parts of visual_review.py and one in-process server round trip."""

import base64
import json
import socket
import struct
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import visual_review as vr  # noqa: E402


def tiny_png(width: int = 3, height: int = 2) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + b"\xff\xff\xff" * width for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return vr.PNG_SIGNATURE + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def pages_doc() -> dict:
    return {
        "round": 2,
        "base_url": "http://localhost:3000",
        "pages": [
            {"id": "home", "name": "/", "url": "http://localhost:3000/", "image": "home.png", "width": 3, "height": 2},
            {"id": "settings", "name": "/settings", "url": "http://localhost:3000/settings", "image": "settings.png", "width": 3, "height": 2},
        ],
    }


class PageIdTests(unittest.TestCase):
    def test_root_is_home(self):
        self.assertEqual(vr.page_id_for("/"), "home")
        self.assertEqual(vr.page_id_for("http://localhost:3000/"), "home")

    def test_nested_route_and_query_dropped(self):
        self.assertEqual(vr.page_id_for("/Settings/Billing?tab=2#x"), "settings-billing")

    def test_full_url_keeps_path_only(self):
        self.assertEqual(vr.page_id_for("https://example.com/a_b/c"), "a-b-c")


class SizeTests(unittest.TestCase):
    def test_parse_size(self):
        self.assertEqual(vr.parse_size("1440x900"), (1440, 900))
        self.assertEqual(vr.parse_size(" 390X844 "), (390, 844))

    def test_parse_size_rejects_junk(self):
        with self.assertRaises(vr.ReviewError):
            vr.parse_size("big")

    def test_png_size(self):
        self.assertEqual(vr.png_size(tiny_png(5, 4)), (5, 4))
        with self.assertRaises(vr.ReviewError):
            vr.png_size(b"GIF89a....................")


class BuildFeedbackTests(unittest.TestCase):
    def test_only_touched_pages_are_listed(self):
        payload = {
            "set_comment": " tighten spacing everywhere ",
            "pages": [
                {"id": "home", "page_comment": "", "annotations": [
                    {"type": "box", "rect": {"x": 1, "y": 1, "w": 1, "h": 1}, "comment": "wrong colour"},
                    {"type": "move", "rect": {"x": 0, "y": 0, "w": 1, "h": 1}, "to": {"x": 2, "y": 1, "w": 1, "h": 1}},
                ], "annotated_png": vr.DATA_URL_PREFIX + base64.b64encode(tiny_png()).decode()},
                {"id": "settings", "page_comment": "  ", "annotations": []},
            ],
        }
        feedback, images = vr.build_feedback(pages_doc(), payload, now="2026-12-18T00:00:00+00:00")
        self.assertEqual(feedback["round"], 2)
        self.assertEqual(feedback["set_comment"], "tighten spacing everywhere")
        self.assertEqual([p["id"] for p in feedback["pages"]], ["home"])
        self.assertEqual(feedback["untouched_pages"], ["settings"])
        notes = feedback["pages"][0]["annotations"]
        self.assertEqual([n["n"] for n in notes], [1, 2])
        self.assertEqual(notes[1]["to"], {"x": 2.0, "y": 1.0, "w": 1.0, "h": 1.0})
        self.assertEqual(notes[1]["comment"], "")
        self.assertEqual(feedback["pages"][0]["annotated_image"], "home.annotated.png")
        self.assertIn("home.annotated.png", images)

    def test_page_comment_alone_counts(self):
        payload = {"pages": [{"id": "settings", "page_comment": "too busy", "annotations": []}]}
        feedback, images = vr.build_feedback(pages_doc(), payload)
        self.assertEqual(feedback["pages"][0]["page_comment"], "too busy")
        self.assertIsNone(feedback["pages"][0]["annotated_image"])
        self.assertEqual(images, {})

    def test_rejects_unknown_page(self):
        with self.assertRaises(vr.ReviewError):
            vr.build_feedback(pages_doc(), {"pages": [{"id": "../etc", "annotations": []}]})

    def test_rejects_bad_annotation_type(self):
        payload = {"pages": [{"id": "home", "annotations": [{"type": "circle", "rect": {"x": 0, "y": 0, "w": 0, "h": 0}}]}]}
        with self.assertRaises(vr.ReviewError):
            vr.build_feedback(pages_doc(), payload)

    def test_move_needs_target(self):
        payload = {"pages": [{"id": "home", "annotations": [{"type": "move", "rect": {"x": 0, "y": 0, "w": 1, "h": 1}}]}]}
        with self.assertRaises(vr.ReviewError):
            vr.build_feedback(pages_doc(), payload)

    def test_rejects_non_png_data_url(self):
        payload = {"pages": [{"id": "home", "page_comment": "x", "annotations": [], "annotated_png": "data:image/png;base64,aGVsbG8="}]}
        with self.assertRaises(vr.ReviewError):
            vr.build_feedback(pages_doc(), payload)

    def test_rejects_non_finite_numbers(self):
        for bad in (float("nan"), float("inf"), 10 ** 400):
            payload = {"pages": [{"id": "home", "annotations": [{"type": "box", "rect": {"x": bad, "y": 0, "w": 1, "h": 1}, "comment": "x"}]}]}
            with self.assertRaises(vr.ReviewError):
                vr.build_feedback(pages_doc(), payload)

    def test_rejects_duplicate_page(self):
        page = {"id": "home", "page_comment": "x", "annotations": []}
        with self.assertRaises(vr.ReviewError):
            vr.build_feedback(pages_doc(), {"pages": [page, page]})


class MergePagesTests(unittest.TestCase):
    def test_first_capture_is_round_one(self):
        doc = vr.merge_pages(None, [{"id": "home"}], "http://x", (10, 10))
        self.assertEqual(doc["round"], 1)
        self.assertEqual(doc["size"], [10, 10])

    def test_recapture_keeps_order_and_bumps_round(self):
        first = vr.merge_pages(None, [{"id": "home", "v": 1}, {"id": "settings", "v": 1}], "http://x", (10, 10))
        second = vr.merge_pages(first, [{"id": "settings", "v": 2}, {"id": "new", "v": 1}], "http://x", (10, 10))
        self.assertEqual(second["round"], 2)
        self.assertEqual([p["id"] for p in second["pages"]], ["home", "settings", "new"])
        self.assertEqual(second["pages"][1]["v"], 2)
        self.assertEqual(first["pages"][1]["v"], 1, "input doc must not be mutated")

    def test_recapture_saves_new_base_url(self):
        first = vr.merge_pages(None, [{"id": "home"}], "http://localhost:3000", (10, 10))
        second = vr.merge_pages(first, [{"id": "home"}], "http://localhost:3001", (10, 10))
        self.assertEqual(second["base_url"], "http://localhost:3001")


def server_frame(payload: bytes, opcode: int = 0x1, fin: bool = True) -> bytes:
    """An unmasked frame as Chrome would send it."""
    first = (0x80 if fin else 0) | opcode
    n = len(payload)
    if n < 126:
        return struct.pack(">BB", first, n) + payload
    if n < 1 << 16:
        return struct.pack(">BBH", first, 126, n) + payload
    return struct.pack(">BBQ", first, 127, n) + payload


class WebSocketTests(unittest.TestCase):
    def test_encode_frame_lengths_and_mask(self):
        mask = b"\x01\x02\x03\x04"
        for size, header_len in ((5, 2), (300, 4), (70000, 10)):
            payload = bytes(range(256)) * (size // 256) + bytes(size % 256)
            frame = vr.encode_frame(payload, 0x1, mask)
            self.assertEqual(frame[0], 0x81)
            self.assertTrue(frame[1] & 0x80, "client frames must be masked")
            body = frame[header_len + 4:]
            self.assertEqual(frame[header_len:header_len + 4], mask)
            self.assertEqual(bytes(b ^ mask[i % 4] for i, b in enumerate(body)), payload)

    def test_recv_text_joins_fragments_and_answers_ping(self):
        client, server = socket.socketpair()
        try:
            big = ("x" * 70000).encode()
            data = server_frame(b"hello ", fin=False) + server_frame(b"ping!", opcode=0x9) + server_frame(big, opcode=0x0)
            writer = threading.Thread(target=server.sendall, args=(data,))  # 70 KB exceeds the socket buffer
            writer.start()
            ws = vr.WebSocket(client)
            self.assertEqual(ws.recv_text(), "hello " + "x" * 70000)
            writer.join(timeout=5)
            pong = server.recv(64)
            self.assertEqual(pong[0], 0x8A)
        finally:
            client.close()
            server.close()

    def test_close_frame_raises(self):
        client, server = socket.socketpair()
        try:
            server.sendall(server_frame(b"", opcode=0x8))
            with self.assertRaises(vr.ReviewError):
                vr.WebSocket(client).recv_text()
        finally:
            client.close()
            server.close()


class FakeWebSocket:
    """Replays scripted DevTools messages; raises socket.timeout when the script runs out."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []
        self.sock = self

    def settimeout(self, _seconds):
        return None

    def send_text(self, text):
        self.sent.append(json.loads(text))

    def recv_text(self):
        if not self.replies:
            raise socket.timeout()
        return json.dumps(self.replies.pop(0))


class DevToolsTests(unittest.TestCase):
    def test_call_buffers_events_until_its_reply(self):
        ws = FakeWebSocket([{"method": "Page.loadEventFired", "params": {}}, {"id": 1, "result": {"ok": True}}])
        tools = vr.DevTools(ws)
        self.assertEqual(tools.call("Page.navigate", url="x"), {"ok": True})
        self.assertEqual(ws.sent[0]["method"], "Page.navigate")
        self.assertEqual(tools.wait_event("Page.loadEventFired", timeout=1)["method"], "Page.loadEventFired")

    def test_call_error_raises(self):
        tools = vr.DevTools(FakeWebSocket([{"id": 1, "error": {"message": "nope"}}]))
        with self.assertRaisesRegex(vr.ReviewError, "Page.navigate failed: nope"):
            tools.call("Page.navigate")

    def test_wait_event_timeout_names_the_event(self):
        tools = vr.DevTools(FakeWebSocket([{"method": "Other.event"}]))
        with self.assertRaisesRegex(vr.DevToolsTimeout, "Page.loadEventFired"):
            tools.wait_event("Page.loadEventFired", timeout=1)


class FullPageTests(unittest.TestCase):
    def test_height_is_clamped(self):
        self.assertEqual(vr.full_page_height({"cssContentSize": {"height": 3348.4}}, 800), 3349)
        self.assertEqual(vr.full_page_height({"cssContentSize": {"height": 300}}, 800), 800)
        self.assertEqual(vr.full_page_height({"contentSize": {"height": 99999}}, 800), vr.MAX_FULL_HEIGHT)


class ServerRoundTripTests(unittest.TestCase):
    def test_submit_writes_feedback_and_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            review = Path(tmp)
            vr.write_json(review / vr.PAGES_FILE, pages_doc())
            (review / "home.png").write_bytes(tiny_png())
            (review / "settings.png").write_bytes(tiny_png())
            server = vr.ReviewServer(("127.0.0.1", 0), review)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                with urllib.request.urlopen(base + "/api/pages") as res:
                    self.assertEqual(json.load(res)["round"], 2)
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(base + "/img/..%2Fpages.json")
                self.assertEqual(ctx.exception.code, 404)
                ctx.exception.close()
                body = json.dumps({"pages": [{"id": "home", "page_comment": "bigger title", "annotations": []}]}).encode()
                forged = [
                    {"Content-Type": "text/plain"},
                    {"Content-Type": "application/json", "Origin": "https://evil.example"},
                    {"Content-Type": "application/json", "Host": "evil.example"},
                ]
                for headers in forged:
                    with self.assertRaises(urllib.error.HTTPError, msg=headers) as ctx:
                        urllib.request.urlopen(urllib.request.Request(base + "/api/feedback", data=body, headers=headers))
                    self.assertEqual(ctx.exception.code, 403)
                    ctx.exception.close()
                self.assertFalse(server.done.is_set())
                req = urllib.request.Request(base + "/api/feedback", data=body, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req) as res:
                    self.assertTrue(json.load(res)["ok"])
                self.assertTrue(server.done.is_set())
                saved = json.loads((review / vr.FEEDBACK_FILE).read_text())
                self.assertEqual(saved["pages"][0]["page_comment"], "bigger title")
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
