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
"""Unit tests for audio_stream.Stream."""

import os
import secrets
import sys
import threading
import unittest
from unittest.mock import patch

os.environ.setdefault("API_KEY", secrets.token_urlsafe(16))
os.environ.setdefault(
    "CONVERSATION_PROFILE_NAME",
    "projects/test-proj/locations/global/conversationProfiles/test-prof",
)
os.environ.setdefault("GCP_PROJECT_ID", "test-proj")
os.environ.setdefault("UI_CONNECTOR", "https://ui-connector.example")
os.environ.setdefault("REDISHOST", "127.0.0.1")
os.environ.setdefault("REDISPORT", "6379")

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

import audio_stream as audio_stream_mod  # pylint: disable=wrong-import-position
from audio_stream import (  # pylint: disable=wrong-import-position
    MAX_DRAIN_BYTES,
    SINGLE_STREAM_HARD_CEILING_SECONDS,
    Stream,
)


class TestAudioStream(unittest.TestCase):
    """Tests buffered audio batching and stream termination."""

    def test_generator_flushes_queued_chunks_before_none_sentinel(self):
        """Yields buffered audio chunks preceding a None sentinel before closing."""
        stream = Stream(rate=8000, chunk_size=160)
        stream.fill_buffer(b"chunk-1-")
        stream.fill_buffer(b"chunk-2")
        stream._buff.put(None)

        yielded = list(stream.generator())

        self.assertEqual(yielded, [b"chunk-1-chunk-2"])
        self.assertEqual(stream.audio_input_chunks, [b"chunk-1-", b"chunk-2"])
        self.assertTrue(stream.closed)

    def test_generator_rotates_at_hard_wall_clock_ceiling_without_is_final(self):
        """Exits generator cleanly at the hard duration ceiling even if is_final is False."""
        stream = Stream(rate=8000, chunk_size=160)
        stream.fill_buffer(b"chunk-1")
        stream.is_final = False

        # First monotonic() call records stream start (1000.0);
        # second call in _next_audio_batch sees elapsed >= hard ceiling.
        with patch.object(
            audio_stream_mod.time,
            "monotonic",
            side_effect=[
                1000.0,
                1000.0 + SINGLE_STREAM_HARD_CEILING_SECONDS,
                1000.0 + SINGLE_STREAM_HARD_CEILING_SECONDS,
            ],
        ):
            yielded = list(stream.generator())

        self.assertEqual(yielded, [])
        # Stream stays open so maintained_streaming_analyze_content restarts it.
        self.assertFalse(stream.closed)
        self.assertEqual(stream.restart_counter, 1)

    def test_hard_ceiling_is_below_sdk_220s_timeout(self):
        """Hard rotation ceiling must beat the Dialogflow SDK 220s default_timeout."""
        self.assertLess(SINGLE_STREAM_HARD_CEILING_SECONDS, 220)
        self.assertEqual(SINGLE_STREAM_HARD_CEILING_SECONDS, 180)

    def test_generator_resets_speech_end_offset_on_restart(self):
        """Stale speech_end_offset from a prior stream must not immediately rotate the next stream."""
        stream = Stream(rate=8000, chunk_size=160)
        stream.speech_end_offset = 120000
        stream.is_final = True
        stream.fill_buffer(b"audio-bytes")
        stream._buff.put(None)

        yielded = list(stream.generator())
        self.assertEqual(yielded, [b"audio-bytes"])
        self.assertEqual(stream.speech_end_offset, 0)

    def test_audio_input_chunks_bounded_and_preserves_lookback(self):
        """Retained audio_input_chunks stay capped at max_lookback * rate while tracking monotonic total."""
        stream = Stream(rate=8000, chunk_size=800)
        stream.stt_model = "latest_long"
        # Feed 40 chunks of 1600 bytes (64,000 bytes = 8s > 3s lookback = 24,000 bytes)
        for idx in range(40):
            stream.fill_buffer(bytes([idx % 256]) * 1600)
        stream._buff.put(None)

        batches = list(stream.generator())
        self.assertEqual(sum(len(b) for b in batches), 64000)
        self.assertEqual(stream.total_audio_bytes_sent, 64000)
        # Every single yielded batch must respect MAX_DRAIN_BYTES
        self.assertTrue(all(len(b) <= MAX_DRAIN_BYTES for b in batches))
        # Retained rolling window is bounded to <= 24,000 bytes (3s * 8000)
        retained = sum(len(c) for c in stream.audio_input_chunks)
        self.assertLessEqual(retained, 24000)
        self.assertGreater(retained, 0)
        # Lookback computes exact unprocessed tail [56000:64000] using total_audio_bytes_sent
        lookback = stream._get_lookback_bytes(processed_bytes_length=56000)
        expected_tail = b"".join(bytes([idx % 256]) * 1600 for idx in range(35, 40))
        self.assertEqual(len(lookback), 8000)
        self.assertEqual(lookback, expected_tail)

    def test_non_fatal_empty_queue_survives_jitter_and_cancel_exits_cleanly(self):
        """Temporary silence/jitter does not terminate generator; cancel_event + wake exits promptly."""
        stream = Stream(rate=8000, chunk_size=160)
        cancel_event = threading.Event()
        chunk_received = threading.Event()

        def _producer():
            # Wait longer than one 0.2s poll timeout before sending audio
            threading.Event().wait(0.25)
            stream.fill_buffer(b"after-jitter")
            chunk_received.wait(timeout=2.0)
            cancel_event.set()
            stream.wake()

        t = threading.Thread(target=_producer, daemon=True)
        t.start()
        yielded = []
        for batch in stream.generator(cancel_event=cancel_event):
            yielded.append(batch)
            chunk_received.set()
        t.join(timeout=2.0)

        self.assertEqual(yielded, [b"after-jitter"])
        self.assertFalse(stream.closed)

    def test_wait_for_audio_blocks_without_busy_spin_after_drain_and_stale_wake(self):
        """wait_for_audio gates on buffer_byte_size > 0, not stale _WAKE_SENTINEL or _has_audio."""
        stream = Stream(rate=8000, chunk_size=1600)
        stream.resume()
        # Drain an exact MAX_DRAIN_BYTES boundary (4 * 1600 == 6400)
        for _ in range(4):
            stream.fill_buffer(b"\x11" * 1600)
        stream._buff.put(None)
        list(stream.generator())
        stream.resume()
        # Inject a stale wake sentinel (as _teardown_stream_rpc does)
        stream.wake()

        # Must block for the timeout and return False (no busy-spin, no false True on wake sentinel)
        import time as _time
        t0 = _time.monotonic()
        has_audio = stream.wait_for_audio(timeout=0.05)
        elapsed = _time.monotonic() - t0
        self.assertFalse(has_audio)
        self.assertGreaterEqual(elapsed, 0.04)

        # Cancelled generator exits immediately without mutating restart_counter
        pre_cancel = threading.Event()
        pre_cancel.set()
        prior_restarts = stream.restart_counter
        self.assertEqual(list(stream.generator(cancel_event=pre_cancel)), [])
        self.assertEqual(stream.restart_counter, prior_restarts)


if __name__ == "__main__":
    unittest.main()
