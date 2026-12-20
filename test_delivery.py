import io
import json
from pathlib import Path
from queue import SimpleQueue
import threading
import unittest
from unittest.mock import Mock, patch

from pet_compose import LocalDelivery, session_home
from pet_reply import PetBubbleApp


class DeliveryTests(unittest.TestCase):
    def test_windows_catalog_path(self):
        path = Path(r"\\?\C:\Users\user\.codex\sessions\2026\session.jsonl")
        self.assertEqual(session_home(path), Path(r"C:\Users\user\.codex"))

    def test_resume_only_wakes_selected_chat(self):
        job = LocalDelivery.__new__(LocalDelivery)
        job.events = SimpleQueue()
        job.cancel = threading.Event()
        job.started = job.completed = False
        item = dict(type="userMessage", content=[dict(text="проверка")])
        events = [
            dict(id=1, result={}), dict(id=2, result=dict(thread=dict(id="target"))),
            dict(method="item/started", params=dict(threadId="other", item=item)),
            dict(method="turn/started", params=dict(threadId="target")),
            dict(method="item/started", params=dict(threadId="target", item=item)),
            dict(method="turn/completed", params=dict(threadId="target", turn=dict(status="completed"))),
        ]
        server = Mock(stdin=io.BytesIO(), stdout=map(json.dumps, events))
        job._resume(server, "target", "проверка", Mock())
        requests = list(map(json.loads, server.stdin.getvalue().splitlines()))
        self.assertEqual([r["method"] for r in requests], ["initialize", "initialized", "thread/resume"])
        self.assertEqual(requests[-1]["params"]["threadId"], "target")
        self.assertTrue(job.completed)
        self.assertEqual(job.events.get_nowait()[0], "accepted")
        self.assertTrue(job.events.empty())

    def send(self):
        app = PetBubbleApp.__new__(PetBubbleApp)
        app.root = Mock()
        app.reply_target = Path("selected")
        app.tracker = Mock(current_file=app.reply_target, answer_revision=1)
        app.reply_job = None
        app.pid = 1
        app.closing = False
        app.reply_drafts = {}
        app.reply_input = Mock()
        app.reply_input.get.return_value = "тест"
        app.reply_status = Mock()
        app._close_reply = Mock()
        job = Mock(events=SimpleQueue(), queued=True)
        with patch("pet_reply.LocalDelivery", return_value=job) as start:
            app._send_reply()
            app._send_reply()
            start.assert_called_once_with(app.reply_target, "тест", 1)
        return app, job, app.root.after.call_args.args[1]

    def test_unconfirmed_queue_keeps_card(self):
        app, job, poll = self.send()
        job.events.put(("done", ""))
        poll()
        app._close_reply.assert_not_called()
        self.assertIn("очереди", app.reply_status.set_text.call_args.args[0])
        self.assertIsNone(app.reply_job)

    def test_error_after_switch_restores_original_draft(self):
        app, job, poll = self.send()
        app.reply_target = app.tracker.current_file = Path("other")
        job.queued = False
        job.events.put(("failed", "error"))
        job.events.put(("done", ""))
        poll()
        self.assertEqual(app.reply_drafts[Path("selected")], "тест")
        app.reply_input.insert.assert_not_called()

    def test_confirmed_message_closes_empty_input(self):
        app, job, poll = self.send()
        app.reply_input.get.return_value = ""
        job.events.put(("accepted", ""))
        job.events.put(("done", ""))
        poll()
        app._close_reply.assert_called_once()
        self.assertEqual(app.pending_dot_wave[:2], (Path("selected"), 1))

    def test_sprite_rechecks_after_interval_without_per_frame_launches(self):
        app = PetBubbleApp.__new__(PetBubbleApp)
        app.user32 = Mock()
        app.user32.GetDpiForWindow.return_value = 96
        app.pid = app.pet_hwnd = 1
        app.sprite_measure_key = (100, 100, 96)
        app.sprite_offsets = (1, 2, 1, 2)
        app.sprite_measure = None
        app.retry_measure_at = 30
        with patch("pet_reply.subprocess.Popen") as launch:
            for i in range(1000):
                self.assertEqual(app._calibrate_anchor((10, 10, 110, 110), i / 100), (11, 12, 111, 112))
            launch.assert_not_called()
            saved = (10, 10, 110, 110)
            app._calibrate_anchor(saved, 30)
            launch.assert_called_once()
            proc = launch.return_value
            proc.poll.return_value = proc.returncode = 0
            proc.communicate.return_value = (b"11 12 111 112", None)
            app.applied_saved_box = (11, 12, 111, 112)
            self.assertEqual(app._calibrate_anchor(saved, 31), (11, 12, 111, 112))
            self.assertIsNone(app.applied_saved_box)
            launch.assert_called_once()

    def test_drag_discards_stale_measurement(self):
        app = PetBubbleApp.__new__(PetBubbleApp)
        app.user32 = Mock()
        app.user32.GetAsyncKeyState.return_value = 0
        app.user32.GetDpiForWindow.return_value = 96
        app.pid = app.pet_hwnd = 1
        app.saved_anchor = (0, 0, 100, 100)
        app.reading_anchor = (200, 200, 300, 300)
        app.previous_overlay_rect = app.reading_anchor
        app.pet_drag = (10, 10, app.saved_anchor)
        app.sprite_measure_key = (100, 100, 96)
        app.sprite_offsets = (0, 0, 0, 0)
        app.last_probe = 10
        proc = Mock(returncode=0)
        proc.poll.return_value = 0
        proc.communicate.return_value = (b"150 150 250 250", None)
        app.sprite_measure = proc, 9, app.saved_anchor, app.sprite_measure_key
        rect = Mock(left=200, top=200, right=300, bottom=300)
        with patch("pet_reply.time.monotonic", return_value=10):
            self.assertEqual(app._tracking_box(rect, 0, 0, 800, 600), (200, 200, 300, 300))
        self.assertEqual(app._calibrate_anchor(app.saved_anchor, 10.1), app.saved_anchor)
        self.assertEqual(app.retry_measure_at, 10.75)
