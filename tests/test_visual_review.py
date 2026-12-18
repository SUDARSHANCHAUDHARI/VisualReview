#!/usr/bin/env python3
"""Unit tests for the pure parts of visual_review.py and one in-process server round trip."""

import base64
import http.client
import json
import os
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


class DevToolsPipeTests(unittest.TestCase):
    def test_recv_splits_on_nul_across_reads(self):
        r, w = os.pipe()
        pipe = vr.DevToolsPipe(r, w)
        try:
            big = "x" * 200000
            writer = threading.Thread(target=os.write, args=(w, b'{"id": 1}\0{"big": "' + big.encode() + b'"}\0'))
            writer.start()  # 200 KB exceeds the pipe buffer
            self.assertEqual(pipe.recv(5), {"id": 1})
            self.assertEqual(pipe.recv(5), {"big": big})
            writer.join(timeout=5)
        finally:
            pipe.close()

    def test_send_appends_nul(self):
        r, w = os.pipe()
        pipe = vr.DevToolsPipe(r, w)
        try:
            pipe.send({"id": 7, "method": "X"})
            self.assertEqual(os.read(r, 100), b'{"id": 7, "method": "X"}\0')
        finally:
            pipe.close()

    def test_send_to_closed_reader_says_chrome_exited(self):
        r, w = os.pipe()
        os.close(r)
        pipe = vr.DevToolsPipe(os.dup(w), w)
        try:
            with self.assertRaisesRegex(vr.ReviewError, "exited"):
                pipe.send({"id": 1})
        finally:
            pipe.close()

    def test_timeout_and_eof(self):
        r, w = os.pipe()
        pipe = vr.DevToolsPipe(r, w)
        with self.assertRaises(vr.DevToolsTimeout):
            pipe.recv(0.05)
        os.close(w)
        with self.assertRaisesRegex(vr.ReviewError, "exited"):
            pipe.recv(1)
        os.close(r)


class FakePipe:
    """Replays scripted DevTools messages; times out when the script runs out."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []

    def send(self, message):
        self.sent.append(message)

    def recv(self, _timeout):
        if not self.replies:
            raise vr.DevToolsTimeout("no reply")
        return self.replies.pop(0)


class DevToolsTests(unittest.TestCase):
    def test_call_buffers_events_until_its_reply(self):
        pipe = FakePipe([{"method": "Page.loadEventFired", "params": {}}, {"id": 1, "result": {"ok": True}}])
        tools = vr.DevTools(pipe)
        tools.session = "S1"
        self.assertEqual(tools.call("Page.navigate", url="x"), {"ok": True})
        self.assertEqual(pipe.sent[0]["method"], "Page.navigate")
        self.assertEqual(pipe.sent[0]["sessionId"], "S1")
        self.assertEqual(tools.wait_event("Page.loadEventFired", timeout=1)["method"], "Page.loadEventFired")

    def test_call_error_raises(self):
        tools = vr.DevTools(FakePipe([{"id": 1, "error": {"message": "nope"}}]))
        with self.assertRaisesRegex(vr.ReviewError, "Page.navigate failed: nope"):
            tools.call("Page.navigate")

    def test_page_attaches_and_uses_the_session(self):
        pipe = FakePipe([
            {"id": 1, "result": {"targetId": "T1"}},
            {"method": "Target.attachedToTarget", "params": {}},
            {"id": 2, "result": {"sessionId": "S9"}},
            {"id": 3, "result": {}},
        ])
        browser = vr.Chrome.__new__(vr.Chrome)  # skip launching a real Chrome
        browser.pipe, browser.saved_profile = pipe, None
        tools = browser.page()
        self.assertEqual([m["method"] for m in pipe.sent], ["Target.createTarget", "Target.attachToTarget", "Page.enable"])
        self.assertEqual(pipe.sent[1]["params"], {"targetId": "T1", "flatten": True})
        self.assertNotIn("sessionId", pipe.sent[1])
        self.assertEqual(pipe.sent[2]["sessionId"], "S9")
        self.assertEqual(tools.session, "S9")

    def test_page_timeout_is_a_clear_error(self):
        browser = vr.Chrome.__new__(vr.Chrome)
        browser.pipe, browser.saved_profile = FakePipe([]), None
        with self.assertRaisesRegex(vr.ReviewError, "did not answer on its DevTools pipe"):
            browser.page()

    def test_profile_in_use_explains_how_to_fix(self):
        class ExitedPipe(FakePipe):
            def recv(self, _timeout):
                raise vr.ReviewError("Chrome closed the DevTools pipe (it exited)")

        browser = vr.Chrome.__new__(vr.Chrome)
        browser.pipe, browser.saved_profile = ExitedPipe([]), Path("/tmp/profile")
        with self.assertRaisesRegex(vr.ReviewError, "login window is still open"):
            browser.page()

    def test_wait_event_timeout_names_the_event(self):
        tools = vr.DevTools(FakePipe([{"method": "Other.event"}]))
        with self.assertRaisesRegex(vr.DevToolsTimeout, "Page.loadEventFired"):
            tools.wait_event("Page.loadEventFired", timeout=1)


def fake_chrome(folder: Path, exit_code: int) -> str:
    """An executable that stands in for Chrome and exits with the given code."""
    path = folder / f"chrome-{exit_code}"
    path.write_text(f"#!/bin/sh\nexit {exit_code}\n")
    path.chmod(0o755)
    return str(path)


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        self.old_env = os.environ.get("VISUAL_REVIEW_CHROME")

    def tearDown(self):
        if self.old_env is None:
            os.environ.pop("VISUAL_REVIEW_CHROME", None)
        else:
            os.environ["VISUAL_REVIEW_CHROME"] = self.old_env
        self.tmp.cleanup()

    def test_close_keeps_a_saved_profile(self):
        profile = self.folder / "profile"
        profile.mkdir()
        browser = vr.Chrome.__new__(vr.Chrome)
        browser.proc, browser.pipe, browser.saved_profile, browser.profile = None, None, profile, str(profile)
        browser.close()
        self.assertTrue(profile.is_dir())

    def test_capture_rejects_a_folder_that_is_not_a_profile(self):
        empty = self.folder / "empty"
        empty.mkdir()
        code = vr.main(["capture", "--dir", str(self.folder / "review"), "--base-url", "http://127.0.0.1:9",
                        "--route", "/", "--profile", str(empty)])
        self.assertEqual(code, vr.EXIT_ERROR)
        self.assertEqual(list(empty.iterdir()), [], "the folder must not be touched")

    def test_login_reports_a_handed_off_chrome(self):
        os.environ["VISUAL_REVIEW_CHROME"] = fake_chrome(self.folder, vr.CHROME_HANDED_OFF)
        code = vr.main(["login", "--profile", str(self.folder / "p"), "--url", "http://127.0.0.1:9/"])
        self.assertEqual(code, vr.EXIT_ERROR)

    def test_login_ok_when_chrome_is_quit(self):
        os.environ["VISUAL_REVIEW_CHROME"] = fake_chrome(self.folder, 0)
        code = vr.main(["login", "--profile", str(self.folder / "p"), "--url", "http://127.0.0.1:9/"])
        self.assertEqual(code, vr.EXIT_OK)
        self.assertEqual((self.folder / "p").stat().st_mode & 0o777, 0o700)


def element(selector: str, x: float, y: float, w: float, h: float) -> dict:
    return {"selector": selector, "tag": "div", "text": selector, "rect": {"x": x, "y": y, "w": w, "h": h}}


PAGE_ELEMENTS = [
    element("main", 0, 0, 1000, 800),
    element("#card", 100, 100, 400, 300),
    element("#card > button", 120, 340, 100, 40),
    element("#sidebar", 600, 0, 300, 800),
]


class ElementMapTests(unittest.TestCase):
    def test_point_picks_the_smallest_elements_under_it(self):
        note = {"type": "point", "rect": {"x": 150, "y": 360, "w": 0, "h": 0}}
        self.assertEqual([e["selector"] for e in vr.match_elements(note, PAGE_ELEMENTS)],
                         ["#card > button", "#card", "main"])

    def test_box_picks_the_best_matching_element(self):
        note = {"type": "box", "rect": {"x": 95, "y": 90, "w": 410, "h": 320}}
        self.assertEqual(vr.match_elements(note, PAGE_ELEMENTS)[0]["selector"], "#card")

    def test_move_matches_on_its_starting_box_and_misses_give_nothing(self):
        note = {"type": "move", "rect": {"x": 600, "y": 0, "w": 300, "h": 800}, "to": {"x": 0, "y": 0, "w": 300, "h": 800}}
        self.assertEqual(vr.match_elements(note, PAGE_ELEMENTS)[0]["selector"], "#sidebar")
        far = {"type": "box", "rect": {"x": 5000, "y": 5000, "w": 10, "h": 10}}
        self.assertEqual(vr.match_elements(far, PAGE_ELEMENTS), [])

    def test_shot_elements_shifts_by_scroll_and_drops_bad_or_offscreen_items(self):
        found = [
            element("#seen", 10, 1010, 50, 50),
            element("#above", 10, 100, 50, 50),
            {"selector": "#broken"},
            element("#nan", float("nan"), 1000, 5, 5),
        ]
        kept = vr.shot_elements(found, (0, 1000), (800, 600))
        self.assertEqual([e["selector"] for e in kept], ["#seen"])
        self.assertEqual(kept[0]["rect"], {"x": 10, "y": 10, "w": 50, "h": 50})
        self.assertEqual(vr.shot_elements("not a list", (0, 0), (10, 10)), [])

    def test_shot_elements_survives_half_emoji_and_huge_numbers(self):
        found = [dict(element("#emoji", 0, 0, 5, 5), text="ab\ud83d"),
                 {"selector": "#huge", "tag": "div", "rect": {"x": 10 ** 400, "y": 0, "w": 1, "h": 1}}]
        kept = vr.shot_elements(found, (0, 0), (10, 10))
        self.assertEqual([e["selector"] for e in kept], ["#emoji"])
        json.dumps(kept, ensure_ascii=False).encode("utf-8")  # must not raise

    def test_feedback_lists_targets_per_mark(self):
        payload = {"pages": [{"id": "home", "annotations": [
            {"type": "point", "rect": {"x": 150, "y": 360, "w": 0, "h": 0}, "comment": "make it red"}]}]}
        feedback, _ = vr.build_feedback(pages_doc(), payload, now="t", elements_for=lambda page: PAGE_ELEMENTS)
        targets = feedback["pages"][0]["annotations"][0]["targets"]
        self.assertEqual(targets[0]["selector"], "#card > button")
        self.assertLessEqual(len(targets), vr.MAX_TARGETS)
        plain, _ = vr.build_feedback(pages_doc(), payload, now="t")
        self.assertNotIn("targets", plain["pages"][0]["annotations"][0])


class DraftTests(unittest.TestCase):
    def test_draft_keeps_only_pages_with_marks_and_validates_them(self):
        payload = {"set_comment": " tighter ", "pages": [
            {"id": "home", "page_comment": "", "annotations": [{"type": "point", "rect": {"x": 1, "y": 1, "w": 0, "h": 0}, "comment": "a"}]},
            {"id": "settings", "page_comment": "", "annotations": []},
        ]}
        draft = vr.build_draft(pages_doc(), payload)
        self.assertEqual(draft["round"], 2)
        self.assertEqual(draft["set_comment"], "tighter")
        self.assertEqual([p["id"] for p in draft["pages"]], ["home"])
        with self.assertRaises(vr.ReviewError):
            vr.build_draft(pages_doc(), {"pages": [{"id": "nope"}]})
        with self.assertRaises(vr.ReviewError):
            vr.build_draft(pages_doc(), {"pages": [{"id": "home", "annotations": [{"type": "point", "rect": {"x": "NaN"}}]}]})

    def test_draft_from_an_older_round_is_ignored(self):
        self.assertEqual(vr.current_draft(pages_doc(), {"round": 1, "pages": [{"id": "home"}]}), {})
        self.assertEqual(vr.current_draft(pages_doc(), None), {})
        self.assertEqual(vr.current_draft(pages_doc(), {"round": 2, "pages": []})["round"], 2)


class DraftServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.review = Path(self.tmp.name)
        vr.write_json(self.review / vr.PAGES_FILE, pages_doc())
        self.server = vr.ReviewServer(("127.0.0.1", 0), self.review)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def post(self, body: bytes) -> int:
        req = urllib.request.Request(self.base + "/api/draft", data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as res:
                return res.status
        except urllib.error.HTTPError as exc:
            exc.close()
            return exc.code

    def get(self) -> dict:
        with urllib.request.urlopen(self.base + "/api/draft") as res:
            return json.load(res)

    def test_draft_waiting_on_the_lock_after_feedback_is_refused(self):
        self.server.sent = True  # feedback saved; done is set only after its reply
        self.assertEqual(self.post(json.dumps({"set_comment": "late"}).encode()), 409)
        self.assertFalse((self.review / vr.DRAFT_FILE).exists())

    def test_empty_draft_removes_the_file_and_oversized_is_refused(self):
        self.assertEqual(self.post(json.dumps({"set_comment": "x"}).encode()), 200)
        self.assertTrue((self.review / vr.DRAFT_FILE).exists())
        self.assertEqual(self.post(json.dumps({"set_comment": "", "pages": []}).encode()), 200)
        self.assertFalse((self.review / vr.DRAFT_FILE).exists())
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        try:  # claim an oversized body; the server must refuse before reading it
            conn.putrequest("POST", "/api/draft")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(vr.MAX_DRAFT_BYTES + 1))
            conn.endheaders()
            self.assertEqual(conn.getresponse().status, 413)
        finally:
            conn.close()

    def test_bad_or_old_draft_files_start_clean(self):
        vr.write_json(self.review / vr.DRAFT_FILE, {"round": 2, "pages": {}})
        self.assertEqual(self.get(), {})
        vr.write_json(self.review / vr.DRAFT_FILE, {"round": 1, "set_comment": "old round", "pages": []})
        self.assertEqual(self.get(), {})
        vr.write_json(self.review / vr.DRAFT_FILE, {"round": 2, "set_comment": "ok", "pages": []})
        self.assertEqual(self.get()["set_comment"], "ok")


PREVIOUS = {"round": 1, "image": "home.prev.png", "width": 3, "height": 2, "annotations": [
    {"n": 1, "type": "box", "rect": {"x": 0, "y": 0, "w": 2, "h": 2}, "comment": "make it blue"},
    {"n": 2, "type": "point", "rect": {"x": 1, "y": 1, "w": 0, "h": 0}, "comment": "bigger"},
]}


class BeforeAfterTests(unittest.TestCase):
    def test_verdicts_are_listed_with_last_rounds_comments(self):
        payload = {"pages": [{"id": "home", "previous_results": [{"n": 2, "status": "not_fixed"}, {"n": 1, "status": "fixed"}]}]}
        feedback, _ = vr.build_feedback(pages_doc(), payload, now="t", previous_for=lambda page: PREVIOUS)
        self.assertEqual(feedback["pages"][0]["previous_round"], {"round": 1, "results": [
            {"n": 1, "type": "box", "rect": {"x": 0, "y": 0, "w": 2, "h": 2}, "comment": "make it blue", "status": "fixed"},
            {"n": 2, "type": "point", "rect": {"x": 1, "y": 1, "w": 0, "h": 0}, "comment": "bigger", "status": "not_fixed"},
        ]})
        self.assertEqual(feedback["untouched_pages"], ["settings"], "a page with only verdicts counts as reviewed")

    def test_bad_verdicts_are_refused(self):
        def build(results, previous=PREVIOUS):
            vr.build_feedback(pages_doc(), {"pages": [{"id": "home", "previous_results": results}]},
                              now="t", previous_for=lambda page: previous)
        for results in ([{"n": 3, "status": "fixed"}], [{"n": 1, "status": "maybe"}], [{"n": True, "status": "fixed"}], "fixed"):
            with self.assertRaises(vr.ReviewError, msg=results):
                build(results)
        with self.assertRaises(vr.ReviewError):  # no previous round for this page
            build([{"n": 1, "status": "fixed"}], previous=None)

    def test_draft_keeps_verdicts(self):
        draft = vr.build_draft(pages_doc(), {"pages": [{"id": "home", "previous_results": [{"n": 1, "status": "fixed"}]}]})
        self.assertEqual(draft["pages"][0]["previous_results"], [{"n": 1, "status": "fixed"}])

    def test_previous_is_the_latest_review_of_the_current_shot(self):
        reviews = {1: {"pages": [{"id": "home"}, {"id": "settings"}]}, 3: {"pages": [{"id": "settings"}]}}
        feedback_of = reviews.get
        # settings shot in round 1, on screen through round 4: its newest review is round 3
        self.assertEqual(vr.choose_previous("settings", 1, 4, feedback_of), 3)
        # home shot in round 2 and never reviewed since: no new previous (the older one is kept)
        self.assertIsNone(vr.choose_previous("home", 2, 4, feedback_of))
        # a review older than the shot belongs to an older shot
        self.assertIsNone(vr.choose_previous("home", 2, 2, feedback_of))
        self.assertEqual(vr.choose_previous("home", 1, 1, feedback_of), 1)

    def test_round_numbers_from_an_edited_file_are_checked(self):
        for bad in (float("inf"), float("nan"), -3, 0, True, "2", None):
            self.assertEqual(vr._round_number(bad, 7), 7, msg=bad)
        self.assertEqual(vr._round_number(4, 7), 4)

    def test_recaptured_pages_record_their_round(self):
        first = vr.merge_pages(None, [{"id": "home", "image": "home.png"}], "http://x", (800, 600))
        second = vr.merge_pages(first, [{"id": "home", "image": "home.png"}], "http://x", (800, 600))
        self.assertEqual(first["pages"][0]["round"], 1)
        self.assertEqual(second["pages"][0]["round"], 2)

    def test_server_serves_last_round_and_its_shot(self):
        with tempfile.TemporaryDirectory() as tmp:
            review = Path(tmp)
            doc = pages_doc()
            doc["pages"][0]["previous"] = {"image": "home.prev.png", "round": 1, "width": 3, "height": 2}
            doc["pages"][1]["previous"] = {"image": "../pages.json", "round": 1, "width": 3, "height": 2}
            vr.write_json(review / vr.PAGES_FILE, doc)
            (review / "home.prev.png").write_bytes(tiny_png())
            vr.write_json(review / "feedback-round-1.json", {"pages": [{"id": "home", "annotations": PREVIOUS["annotations"]}]})
            server = vr.ReviewServer(("127.0.0.1", 0), review)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                with urllib.request.urlopen(base + "/api/previous") as res:
                    found = json.load(res)
                self.assertEqual(list(found), ["home"], "a previous image outside the page's own name is ignored")
                self.assertEqual([n["comment"] for n in found["home"]["annotations"]], ["make it blue", "bigger"])
                with urllib.request.urlopen(base + "/img/home.prev.png") as res:
                    self.assertEqual(res.read(), tiny_png())
            finally:
                server.shutdown()
                server.server_close()


class FullPageTests(unittest.TestCase):
    def test_height_is_clamped(self):
        self.assertEqual(vr.full_page_height({"cssContentSize": {"height": 3348.4}}, 800), 3349)
        self.assertEqual(vr.full_page_height({"cssContentSize": {"height": 300}}, 800), 800)
        self.assertEqual(vr.full_page_height({"contentSize": {"height": 99999}}, 800), vr.MAX_FULL_HEIGHT)


class ServerRoundTripTests(unittest.TestCase):
    def test_submit_writes_feedback_and_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            review = Path(tmp)
            doc = pages_doc()
            doc["pages"][0]["elements"] = "home.elements.json"
            vr.write_json(review / vr.PAGES_FILE, doc)
            vr.write_json(review / "home.elements.json", {"page": "home", "elements": [element("#title", 0, 0, 3, 2)]})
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
                body = json.dumps({"pages": [{"id": "home", "page_comment": "bigger title", "annotations": [
                    {"type": "point", "rect": {"x": 1, "y": 1, "w": 0, "h": 0}, "comment": "this"}]}]}).encode()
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
                json_headers = {"Content-Type": "application/json"}
                draft = json.dumps({"set_comment": "wip", "pages": []}).encode()
                with urllib.request.urlopen(urllib.request.Request(base + "/api/draft", data=draft, headers=json_headers)) as res:
                    self.assertTrue(json.load(res)["ok"])
                with urllib.request.urlopen(base + "/api/draft") as res:
                    self.assertEqual(json.load(res)["set_comment"], "wip")
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(urllib.request.Request(base + "/api/draft", data=draft, headers={"Content-Type": "text/plain"}))
                self.assertEqual(ctx.exception.code, 403)
                ctx.exception.close()
                req = urllib.request.Request(base + "/api/feedback", data=body, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req) as res:
                    self.assertTrue(json.load(res)["ok"])
                self.assertTrue(server.done.is_set())
                saved = json.loads((review / vr.FEEDBACK_FILE).read_text())
                self.assertEqual(saved["pages"][0]["page_comment"], "bigger title")
                self.assertEqual(saved["pages"][0]["annotations"][0]["targets"][0]["selector"], "#title")
                self.assertFalse((review / vr.DRAFT_FILE).exists(), "sending clears the draft")
                with self.assertRaises(urllib.error.HTTPError) as ctx:  # a late autosave must not bring it back
                    urllib.request.urlopen(urllib.request.Request(base + "/api/draft", data=draft, headers=json_headers))
                self.assertEqual(ctx.exception.code, 409)
                ctx.exception.close()
                self.assertFalse((review / vr.DRAFT_FILE).exists())
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
