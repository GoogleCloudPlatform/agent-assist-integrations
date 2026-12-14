# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Unit tests for AudioHook lifecycle stability, frame guards, and call_time banner."""

import importlib.util
import json
import os
import secrets
import sys
import threading
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

os.environ.setdefault("API_KEY", secrets.token_urlsafe(8))
os.environ.setdefault(
    "CONVERSATION_PROFILE_NAME",
    "projects/fake-project/locations/asia-northeast1/conversationProfiles/fake-profile",
)
os.environ.setdefault("GCP_PROJECT_ID", "fake-project")
os.environ.setdefault("UI_CONNECTOR", "https://fake-ui-connector")
os.environ.setdefault("REDISHOST", "localhost")
os.environ.setdefault("REDISPORT", "6379")
os.environ.setdefault(
    "REDIS_CA_CERT_PEM",
    "-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----",
)
os.environ.setdefault("REDIS_PASSWORD", secrets.token_urlsafe(12))

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))


class _FakeNotFound(Exception):
    pass


class _FakeFailedPrecondition(Exception):
    pass


class _FakeConnectionClosed(Exception):
    pass


_mock_google = MagicMock()
_mock_google_auth = MagicMock()
_mock_google_auth.default.return_value = (MagicMock(), "fake-project")
_mock_google.auth = _mock_google_auth

_mock_exceptions = MagicMock()
_mock_exceptions.NotFound = _FakeNotFound
_mock_exceptions.FailedPrecondition = _FakeFailedPrecondition

_mock_flask_sock = MagicMock()
_mock_flask_sock.Sock.return_value.route.side_effect = lambda *a, **kw: (lambda f: f)

for _mod, _val in [
    ("google", _mock_google),
    ("google.auth", _mock_google_auth),
    ("google.auth.transport", MagicMock()),
    ("google.auth.transport.requests", MagicMock()),
    ("google.oauth2", MagicMock()),
    ("google.oauth2.id_token", MagicMock()),
    ("google.api_core", MagicMock()),
    ("google.api_core.client_options", MagicMock()),
    ("google.api_core.exceptions", _mock_exceptions),
    ("google.cloud", MagicMock()),
    ("google.cloud.dialogflow_v2beta1", MagicMock()),
    ("redis", MagicMock()),
    ("flask_sock", _mock_flask_sock),
    ("requests", MagicMock()),
]:
    sys.modules.setdefault(_mod, _val)

_HAS_NUMPY = importlib.util.find_spec("numpy") is not None

for _opt_mod in ("flask", "simple_websocket", "numpy"):
    if _opt_mod not in sys.modules and importlib.util.find_spec(_opt_mod) is None:
        sys.modules[_opt_mod] = MagicMock()

import audiohook_blueprint  # noqa: E402
import audiohook_config  # noqa: E402
from audiohook import AudioHook, DEFAULT_CONVERSATION_ID  # noqa: E402


class TestAudiohookStability(unittest.TestCase):
    """Tests AudioHook stability fixes, orphan cleanup, and call_time banner."""

    def setUp(self):
        self._orig_tz = audiohook_config.config.conversation_timezone

    def tearDown(self):
        audiohook_config.config.conversation_timezone = self._orig_tz

    def test_banner_includes_call_time_and_honors_conversation_timezone(self):
        """Message #0 banner injects call_time=HH:MM using CONVERSATION_TIMEZONE."""
        fixed_utc = datetime(2026, 6, 15, 14, 30, tzinfo=timezone.utc)

        class _FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_utc.astimezone(tz) if tz else fixed_utc

        with patch.object(audiohook_blueprint, "datetime", _FakeDatetime):
            audiohook_config.config.conversation_timezone = "Asia/Tokyo"
            banner_jst = audiohook_blueprint.build_summarization_context_banner("Support")
            self.assertIn("call_date=2026/06/15", banner_jst)
            self.assertIn("call_time=23:30", banner_jst)
            self.assertIn("lob=support", banner_jst)

            audiohook_config.config.conversation_timezone = "UTC"
            banner_utc = audiohook_blueprint.build_summarization_context_banner("Sales")
            self.assertIn("call_date=2026/06/15", banner_utc)
            self.assertIn("call_time=14:30", banner_utc)
            self.assertIn("lob=sales", banner_utc)

            # Invalid timezone falls back gracefully to UTC+09:00
            audiohook_config.config.conversation_timezone = "Invalid/Zone"
            banner_fallback = audiohook_blueprint.build_summarization_context_banner("Default")
            self.assertRegex(banner_fallback, r"call_time=\d{2}:\d{2}")
            self.assertIn("call_time=23:30", banner_fallback)

    def test_complete_conversation_once_idempotent_and_skips_probes(self):
        """Completes real conversations at most once and ignores probes or already-completed errors."""
        mock_api = MagicMock()
        state = audiohook_blueprint.OpenConversationState(
            agent_thread=MagicMock(),
            user_thread=MagicMock(),
            conversation_name="projects/p/locations/l/conversations/aconv-1",
            is_opened=True,
        )
        audiohook_blueprint.complete_conversation_once(mock_api, state)
        audiohook_blueprint.complete_conversation_once(mock_api, state)
        mock_api.complete_conversation.assert_called_once_with(
            "projects/p/locations/l/conversations/aconv-1"
        )

        # Connection probe must be skipped
        mock_api.reset_mock()
        probe_state = audiohook_blueprint.OpenConversationState(
            agent_thread=MagicMock(),
            user_thread=MagicMock(),
            conversation_name=f"projects/p/locations/l/conversations/a{DEFAULT_CONVERSATION_ID}",
            is_opened=True,
        )
        audiohook_blueprint.complete_conversation_once(mock_api, probe_state)
        mock_api.complete_conversation.assert_not_called()

        # FailedPrecondition / NotFound must be swallowed cleanly
        for exc_cls in (_FakeFailedPrecondition, _FakeNotFound):
            mock_api.complete_conversation.side_effect = exc_cls("already done")
            err_state = audiohook_blueprint.OpenConversationState(
                agent_thread=MagicMock(),
                user_thread=MagicMock(),
                conversation_name="projects/p/locations/l/conversations/aconv-2",
                is_opened=True,
            )
            with patch.object(audiohook_blueprint, "FailedPrecondition", _FakeFailedPrecondition), \
                 patch.object(audiohook_blueprint, "NotFound", _FakeNotFound):
                audiohook_blueprint.complete_conversation_once(mock_api, err_state)

    def test_run_audiohook_connection_completes_conversation_on_abrupt_disconnect(self):
        """Abrupt websocket drop still triggers complete_conversation_once in finally."""
        mock_api = MagicMock()
        open_state = audiohook_blueprint.OpenConversationState(
            agent_thread=MagicMock(),
            user_thread=MagicMock(),
            conversation_name="projects/p/locations/l/conversations/aorphan-1",
            is_opened=True,
        )

        def _fake_session(_ws, _agent, _cust, ws_lock=None, close_event=None, session_holder=None):
            session_holder["dialogflow_api"] = mock_api
            session_holder["open_conversation_state"] = open_state
            raise RuntimeError("abrupt drop")

        with patch.object(audiohook_blueprint, "ConnectionClosed", _FakeConnectionClosed), \
             patch.object(audiohook_blueprint, "handle_audiohook_session", side_effect=_fake_session):
            audiohook_blueprint.run_audiohook_connection(MagicMock())

        mock_api.complete_conversation.assert_called_once_with(
            "projects/p/locations/l/conversations/aorphan-1"
        )

        # Mid-open failure after create_conversation still completes via fallback conversation_name
        mock_api.reset_mock()

        def _fake_mid_open_error(_ws, _agent, _cust, ws_lock=None, close_event=None, session_holder=None):
            session_holder["dialogflow_api"] = mock_api
            session_holder["conversation_name"] = "projects/p/locations/l/conversations/amid-open-1"
            raise RuntimeError("participant create failed")

        with patch.object(audiohook_blueprint, "ConnectionClosed", _FakeConnectionClosed), \
             patch.object(audiohook_blueprint, "handle_audiohook_session", side_effect=_fake_mid_open_error):
            audiohook_blueprint.run_audiohook_connection(MagicMock())

        mock_api.complete_conversation.assert_called_once_with(
            "projects/p/locations/l/conversations/amid-open-1"
        )

    def test_safe_ws_send_blocks_resume_after_close_event(self):
        """Background wait_for_redis_resume does not write to ws after atomic close_after_send."""
        ws = MagicMock()
        ws_lock = threading.Lock()
        close_event = threading.Event()
        audiohook = MagicMock()
        audiohook.create_close_message.return_value = {"type": "closed"}
        state = MagicMock(conversation_name="projects/p/locations/l/conversations/a1")

        sent = audiohook_blueprint._safe_ws_send(
            ws, ws_lock, close_event, audiohook.create_close_message, close_after_send=True
        )
        self.assertTrue(sent)
        self.assertTrue(close_event.is_set())
        ws.send.reset_mock()

        with patch.object(audiohook_blueprint, "await_redis", return_value=True):
            audiohook_blueprint.wait_for_redis_resume(state, audiohook, ws, ws_lock, close_event)

        ws.send.assert_not_called()
        audiohook.create_resume_message.assert_not_called()

    def test_handle_audio_frame_guards_odd_empty_and_none_frames(self):
        """Malformed binary frames are safely dropped without raising ValueError."""
        cust_stream = MagicMock()
        agent_stream = MagicMock()

        audiohook_blueprint._handle_audio_frame(None, cust_stream, agent_stream)
        audiohook_blueprint._handle_audio_frame(b"", cust_stream, agent_stream)
        audiohook_blueprint._handle_audio_frame(b"\xff", cust_stream, agent_stream)
        audiohook_blueprint._handle_audio_frame(b"\x01\x02\x03", cust_stream, agent_stream)
        cust_stream.fill_buffer.assert_not_called()
        agent_stream.fill_buffer.assert_not_called()

        # Valid 4-byte stereo frame splits cleanly into 2 customer + 2 agent bytes
        if _HAS_NUMPY:
            import numpy as real_np
            with patch.object(audiohook_blueprint, "np", real_np):
                audiohook_blueprint._handle_audio_frame(b"\x10\x20\x30\x40", cust_stream, agent_stream)
            cust_stream.fill_buffer.assert_called_once_with(b"\x10\x30")
            agent_stream.fill_buffer.assert_called_once_with(b"\x20\x40")

    def test_safe_ws_send_concurrent_threads_preserve_monotonic_sequence(self):
        """Concurrent _safe_ws_send calls emit strictly increasing server_sequence and stop on close."""
        sent_payloads = []
        ws = MagicMock()
        ws.send.side_effect = sent_payloads.append
        ws_lock = threading.Lock()
        close_event = threading.Event()
        audiohook = AudioHook()
        audiohook.id = "session-1"
        barrier = threading.Barrier(6)

        def _worker(idx: int):
            barrier.wait(timeout=2.0)
            for _ in range(5):
                audiohook_blueprint._safe_ws_send(
                    ws, ws_lock, close_event, audiohook.create_pong_message
                )
            if idx == 0:
                audiohook_blueprint._safe_ws_send(
                    ws, ws_lock, close_event, audiohook.create_close_message, close_after_send=True
                )

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=3.0)

        self.assertTrue(close_event.is_set())
        parsed = [json.loads(p) for p in sent_payloads]
        seqs = [m["seq"] for m in parsed]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
        self.assertEqual(parsed[-1]["type"], "closed")

    def test_run_audiohook_connection_finally_waits_for_ws_lock_before_closing(self):
        """run_audiohook_connection's finally acquires ws_lock before setting close_event."""
        in_send = threading.Event()
        release_send = threading.Event()
        send_finished_before_return = []

        def _fake_session(_ws, _agent, _cust, ws_lock=None, close_event=None, session_holder=None):
            def _bg_sender():
                with ws_lock:
                    in_send.set()
                    release_send.wait(timeout=2.0)
                    send_finished_before_return.append(close_event.is_set())

            t = threading.Thread(target=_bg_sender, daemon=True)
            t.start()
            in_send.wait(timeout=2.0)
            threading.Timer(0.03, release_send.set).start()
            raise RuntimeError("abrupt drop")

        with patch.object(audiohook_blueprint, "ConnectionClosed", _FakeConnectionClosed), \
             patch.object(audiohook_blueprint, "handle_audiohook_session", side_effect=_fake_session):
            audiohook_blueprint.run_audiohook_connection(MagicMock())

        self.assertEqual(send_finished_before_return, [False])

    def test_discarded_v2_parameters_logged_accurately(self):
        """AudioHook v2 'discarded' reads parameters.start and parameters.discarded."""
        msg = {
            "version": "2",
            "type": "discarded",
            "parameters": {"start": "PT10S", "discarded": "PT2.5S"},
        }
        with patch.object(audiohook_blueprint.logging, "info") as mock_info:
            should_close = audiohook_blueprint.process_ongoing_conversation_messages(
                msg,
                MagicMock(),
                MagicMock(),
                MagicMock(),
                MagicMock(),
                MagicMock(),
                MagicMock(),
            )
        self.assertFalse(should_close)
        mock_info.assert_called_once()
        args = mock_info.call_args[0]
        self.assertIn("'PT10S'", args[1])
        self.assertIn("'PT2.5S'", args[2])


if __name__ == "__main__":
    unittest.main()
