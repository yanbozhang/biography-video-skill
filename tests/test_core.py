import json
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from biography_video.cli import demo_input
from biography_video.models import Project, Settings, Storyboard
from biography_video.providers.demo import DemoProvider
from biography_video.runner import Runner, project_lock
from biography_video.store import Store, BudgetExceeded, SubmissionUnknown, digest


class Workspace(unittest.TestCase):
    def setUp(self):
        parent = os.environ.get("BIOGRAPHY_TEST_TMP")
        if parent:
            Path(parent).mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=parent)
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def project(self):
        p, c = demo_input(self.root / "input", "realistic")
        return Project.model_validate_json(p.read_text()), Settings.model_validate_json(c.read_text())


class InputTests(Workspace):
    def test_calendar_and_stages_are_hard_gates(self):
        project, _ = self.project()
        raw = project.model_dump(mode="json")
        raw["events"][0]["date"] = "1986-02-30"
        with self.assertRaises(ValueError):
            Project.model_validate(raw)
        raw = project.model_dump(mode="json")
        raw["events"][0]["stage_id"] = "stage_2"
        with self.assertRaises(ValueError):
            Project.model_validate(raw)

    def test_birthday_boundary_and_stage_range(self):
        from datetime import date
        p, _ = self.project()
        self.assertEqual(p.age_at(date(2002, 4, 17)), 21)
        self.assertEqual(p.age_at(date(2002, 4, 18)), 22)
        raw = p.model_dump(mode="json")
        raw["events"][1]["date"] = "2003-01-01"
        self.assertEqual(Project.model_validate(raw).events[1].date, date(2003, 1, 1))

    def test_age_inference_requires_permission(self):
        p, _ = self.project()
        raw = p.model_dump(mode="json")
        raw["stages"][0]["evidence"] = "age_inference"
        with self.assertRaises(ValueError):
            Project.model_validate(raw)

    def test_capability_evidence_required(self):
        with self.assertRaises(ValueError):
            Settings(capabilities={"verified": True})

    def test_board_must_cover_audio_and_each_second(self):
        p, s = self.project()
        provider = DemoProvider(s, self.root / "provider")
        payload = {"events": [e.model_dump(mode="json") for e in p.events], "style": "realistic", "durations": [5],
                   "audio_seconds": {e.id: 4 for e in p.events}}
        b = provider.chat("DIRECTOR", json.dumps(payload))
        board = Storyboard.model_validate(b).check(p, s, payload["audio_seconds"])
        with self.assertRaises(ValueError):
            board.check(p, s, {e.id: 50 for e in p.events})
        b["shots"][0]["beats"].pop()
        with self.assertRaises(ValueError):
            Storyboard.model_validate(b)


class LedgerTests(Workspace):
    def test_reservation_is_atomic_and_idempotent(self):
        store = Store(self.root / "jobs.sqlite", Decimal("1"))
        try:
            store.reserve("a", "image", Decimal(".6"))
            store.reserve("a", "image", Decimal(".6"))
            with self.assertRaises(BudgetExceeded):
                store.reserve("b", "image", Decimal(".6"))
            self.assertEqual(store.summary()["reserved_upper_bound_usd"], "0.6")
        finally:
            store.close()

    def test_crash_retains_cost_and_marks_unknown(self):
        path = self.root / "jobs.sqlite"
        s = Store(path, Decimal("1"))
        s.reserve("x", "video", Decimal(".3"))
        s.transition("x", "SUBMITTING")
        s.close()
        s = Store(path, Decimal("1"))
        try:
            s.recover_crashes()
            self.assertEqual(s.get("x")["status"], "UNKNOWN")
            self.assertEqual(s.summary()["reserved_upper_bound_usd"], "0.3")
            s.transition("x", "PENDING", remote_id="existing-id")
            s.transition("x", "SUCCEEDED", result={"ok": True})
            with self.assertRaises(ValueError):
                s.transition("x", "PENDING")
        finally:
            s.close()

    def test_second_process_cannot_lock_same_run(self):
        with project_lock(self.root):
            with self.assertRaises(RuntimeError):
                with project_lock(self.root):
                    self.fail("第二把锁不应成功")


class RunnerTests(Workspace):
    def setUp(self):
        super().setUp()
        p, s = self.project()
        self.runner = Runner(p, s, DemoProvider(s, self.root / "provider"), self.root / "run", self.root / "input")

    def tearDown(self):
        self.runner.close()
        super().tearDown()

    def test_unknown_json_submit_is_never_repeated(self):
        calls = []
        def fail():
            calls.append(1)
            raise SubmissionUnknown("unknown")
        with self.assertRaises(SubmissionUnknown):
            self.runner.json_job("test", {}, fail)
        with self.assertRaises(SubmissionUnknown):
            self.runner.json_job("test", {}, fail)
        self.assertEqual(len(calls), 1)

    def test_file_content_changes_invalidate_request(self):
        ref = self.root / "ref.txt"
        ref.write_text("aaa")
        key = self.runner.fingerprint("image", {"prompt": "same"}, [ref])
        stat = ref.stat()
        ref.write_text("bbb")
        os.utime(ref, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertNotEqual(key, self.runner.fingerprint("image", {"prompt": "same"}, [ref]))

    def test_music_does_not_invalidate_model_requests(self):
        key = self.runner.fingerprint("image", {"prompt": "same"})
        self.runner.project.music = "new-music.wav"
        self.assertEqual(key, self.runner.fingerprint("image", {"prompt": "same"}))

    def test_pending_video_resumes_same_remote_id(self):
        provider = self.runner.provider
        ref = self.root / "ref.png"
        from PIL import Image
        Image.new("RGB", (10, 10)).save(ref)
        calls = {"submit": 0, "query": []}
        def submit(*args):
            calls["submit"] += 1
            return "known-task"
        def poll(task):
            calls["query"].append(task)
            return {"status": "PENDING"}
        provider.submit_video, provider.poll_video = submit, poll
        self.runner.settings.poll_limit = 1
        with patch("biography_video.runner.time.sleep"):
            for _ in range(2):
                with self.assertRaises(TimeoutError):
                    self.runner.video_job("prompt", ref, 5, "640:360", 0)
        self.assertEqual(calls, {"submit": 1, "query": ["known-task", "known-task"]})

    def test_real_api_preflight_requires_authorization(self):
        self.runner.provider.demo = False
        with self.assertRaisesRegex(ValueError, "授权"):
            self.runner.preflight()
