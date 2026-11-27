"""Regression checks for lifecycle timers and worker-to-UI delivery."""
import threading
import unittest
from unittest.mock import Mock

from pet_reply import PetBubbleApp, extract_assistant_text


class BubbleCallbacksTest(unittest.TestCase):
    def setUp(self):
        self.app = PetBubbleApp.__new__(PetBubbleApp)
        self.app.root = Mock()
        self.app.tracker = Mock()
        self.app.closing = False

    def test_transient_position_error_does_not_stop_tracking(self):
        self.app._pet_is_alive_and_visible = Mock(return_value=(True, object()))
        self.app._position_windows = Mock(side_effect=OSError())
        with self.assertRaises(OSError):
            self.app._tick_follow_and_lifecycle()
        self.app.root.after.assert_called_once_with(500, self.app._tick_follow_and_lifecycle)

    def test_transient_chat_error_does_not_stop_polling(self):
        self.app.tracker.poll.side_effect = OSError()
        with self.assertRaises(OSError):
            self.app._tick_poll_answers()
        self.app.root.after.assert_called_once_with(700, self.app._tick_poll_answers)

    def test_stale_audio_completion_does_not_reset_new_playback(self):
        self.app.speaker = Mock(speaking=False)
        self.app.speech_poll = None
        self.app.tts_btn = Mock()
        self.app.current_answer = Mock(return_value="test")
        self.app.speak_answer()
        first_done = self.app.speaker.speak_async.call_args.kwargs["on_done"]
        self.app.speak_answer()
        second_done = self.app.speaker.speak_async.call_args.kwargs["on_done"]
        poll = self.app.root.after.call_args.args[1]
        self.app.root.reset_mock()
        thread = threading.Thread(target=first_done)
        thread.start()
        thread.join()
        self.app.root.after.assert_not_called()
        poll()
        self.app.tts_btn.set_symbol.assert_called_with("stop")
        second_done()
        self.app.root.after.call_args.args[1]()
        self.app.tts_btn.set_symbol.assert_called_with("speaker")

    def test_invalid_message_parts_do_not_discard_valid_text(self):
        payload = {"type": "message", "role": "assistant", "content": None}
        record = {"type": "response_item", "payload": payload}
        self.assertIsNone(extract_assistant_text(record))
        payload["content"] = [{"type": "text", "text": None}, {"type": "text", "text": "ok"}]
        self.assertEqual(extract_assistant_text(record), "ok")


if __name__ == "__main__":
    unittest.main()
