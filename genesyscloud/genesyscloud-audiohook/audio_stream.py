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

"""Referenced implementation from
https://github.com/GoogleCloudPlatform/python-docs-samples/blob/main/dialogflow/streaming_transcription.py
"""
import logging
import queue
import threading
import time

import google.cloud.dialogflow_v2beta1 as dialogflow

from audiohook_config import config

MAX_BUFFER_SECONDS = 10
MAX_DRAIN_BYTES = 6400
QUEUE_POLL_TIMEOUT_SECONDS = 0.2
SINGLE_STREAM_MAX_DURATION = 90000
# Hard wall-clock ceiling (seconds) to force a clean half-close and stream
# rotation even if STT never emits is_final. Must stay well below the
# Dialogflow Python SDK ParticipantsTransport default_timeout (220.0s).
SINGLE_STREAM_HARD_CEILING_SECONDS = 180
_WAKE_SENTINEL = b""
class Stream:
    """Opens a stream as a generator yielding the audio chunks.
    The generator method returns an iterator that contains subsequent audio
    bytes received from audio source to the StreamingAnalyzeContentRequest
    Reference: https://cloud.google.com/python/docs/reference/dialogflow/latest/google.cloud.dialogflow_v2.services.participants.ParticipantsAsyncClient"""

    def __init__(self, rate, chunk_size):
        self._rate = rate
        self.chunk_size = chunk_size
        self._num_channels = 1
        self._buff = queue.Queue()
        self.is_final = False
        self.closed = False
        self.terminate = False
        # Count the number of times the stream analyze content restarts.
        self.restart_counter = 0
        self.last_start_time = 0
        self.total_input_audio_time = 0
        # Time end of the last is_final in millisecond since last_start_time.
        self.is_final_offset = 0
        # Time end of the interim result speech end offset in milliseconds.
        self.speech_end_offset = 0
        # Save the most recent lookback window of audio chunks for replay after restart.
        # stt model
        self.stt_model = "chirp_3"
        self.audio_input_chunks = []
        self.total_audio_bytes_sent = 0
        self._retained_audio_bytes = 0
        self.new_stream = True
        # Only MULAW audio encodings are currently supported in Audiohook
        # Monitor
        self.audio_encoding = dialogflow.AudioEncoding.AUDIO_ENCODING_MULAW
        self.buffer_byte_size = 0
        self._lock = threading.Lock()
        # Set while Audiohook is streaming audio (after "resumed"), cleared
        # while it is paused. Streaming threads wait on it instead of
        # busy-spinning while the stream is closed.
        self.active = threading.Event()
        # Set when non-empty audio bytes are queued in _buff.
        self._has_audio = threading.Event()
        # Set once the Audiohook session has ended.
        self.stopped = threading.Event()
        # Monotonic timestamp when the current stream generator started.
        self._stream_start_monotonic = None

    def wake(self):
        """Unblocks a thread waiting on _buff.get() without closing the stream."""
        self._buff.put(_WAKE_SENTINEL)

    def _decrement_buffer_bytes(self, amount: int) -> None:
        """Decrements buffer_byte_size under _lock and clears _has_audio when empty."""
        with self._lock:
            self.buffer_byte_size = max(0, self.buffer_byte_size - amount)
            if self.buffer_byte_size == 0 and not self.closed and not self.terminate:
                self._has_audio.clear()

    def wait_for_audio(self, timeout: float = 0.5) -> bool:
        """Waits until real audio bytes are queued or the stream is paused/stopped."""
        with self._lock:
            if self.closed or self.terminate:
                return False
            if self.buffer_byte_size > 0:
                return True
            self._has_audio.clear()
        self._has_audio.wait(timeout=timeout)
        with self._lock:
            return not self.closed and not self.terminate and self.buffer_byte_size > 0

    def resume(self):
        """Re-open the stream after an Audiohook "resumed" message."""
        with self._lock:
            self.closed = False
            if self.buffer_byte_size == 0:
                self._has_audio.clear()
            else:
                self._has_audio.set()
        self.active.set()

    def pause(self):
        """Close the current stream after an Audiohook "paused" message."""
        with self._lock:
            self.closed = True
            self._has_audio.set()
        self.active.clear()
        self.wake()

    def stop(self):
        """Permanently stop the stream when the Audiohook session ends.

        Safe to call more than once. Wakes up any waiting streaming thread;
        the audio generator exits on its next closed check.
        """
        with self._lock:
            self.closed = True
            self.terminate = True
            self._has_audio.set()
        self.stopped.set()
        self.active.set()
        self.wake()

    def fill_buffer(self, in_data):
        """Append audio data to buffer if not full"""
        if not in_data:
            return
        with self._lock:
            self._buff.put(in_data)
            self.buffer_byte_size += len(in_data)
            self._has_audio.set()
            # Drop excessive audio if buffer exceeds 10 seconds (approx 80KB for 8kHz MULAW)
            max_buffer_bytes = MAX_BUFFER_SECONDS * self._rate

            while self.buffer_byte_size > max_buffer_bytes:
                try:
                    dropped_chunk = self._buff.get_nowait()
                    if dropped_chunk:
                        self.buffer_byte_size = max(
                            0, self.buffer_byte_size - len(dropped_chunk)
                        )
                except queue.Empty:
                    logging.debug(
                        "Buffer size: %s, max buffer size: %s",
                        repr(self.buffer_byte_size),
                        repr(max_buffer_bytes),
                    )
                    break
    def define_audio_config(
            self,
            conversation_profile: dialogflow.ConversationProfile):
        """The Audiohook client will currently only offer PCMU.
        Reference:
        https://cloud.google.com/agent-assist/docs/extended-streaming
        https://developer.genesys.cloud/devapps/audiohook/session-walkthrough#audio-streaming
        """

        language_code = conversation_profile.stt_config.language_code or "en-US"
        self.stt_model = conversation_profile.stt_config.model or "chirp_3"
        audio_input_config = dialogflow.InputAudioConfig(
            audio_encoding=self.audio_encoding,
            sample_rate_hertz=self._rate,
            language_code=language_code,
            model=self.stt_model,
            model_variant="USE_ENHANCED",
            enable_automatic_punctuation=True)
        logging.debug("Input audio config %s ", audio_input_config)
        return audio_input_config

    def _record_audio_chunks(self, chunks):
        """Appends chunks to rolling lookback list bounded by max_lookback * rate."""
        max_lookback_bytes = max(0, int(config.max_lookback * self._rate))
        for chunk in chunks:
            chunk_len = len(chunk)
            self.total_audio_bytes_sent += chunk_len
            if max_lookback_bytes == 0:
                continue
            retained_chunk = (
                chunk[-max_lookback_bytes:]
                if chunk_len > max_lookback_bytes
                else chunk
            )
            self.audio_input_chunks.append(retained_chunk)
            self._retained_audio_bytes += len(retained_chunk)
        while self._retained_audio_bytes > max_lookback_bytes and self.audio_input_chunks:
            oldest = self.audio_input_chunks.pop(0)
            self._retained_audio_bytes = max(0, self._retained_audio_bytes - len(oldest))

    def _get_lookback_bytes(self, processed_bytes_length):
        """Returns unprocessed lookback audio bytes when restarting non-chirp_3 streams."""
        if processed_bytes_length == 0 or self.stt_model == "chirp_3":
            return b""
        audio_bytes = b"".join(self.audio_input_chunks)
        if not audio_bytes:
            return b""
        # Lookback for unprocessed audio data using monotonic total bytes sent.
        # ApproximatesBytes = Rate(Sample per Second) * Duration(Seconds) * BitRate(Bits per Sample) / 8
        # reference https://en.wikipedia.org/wiki/G.711
        unprocessed_length = int(self.total_audio_bytes_sent - processed_bytes_length)
        need_to_process_length = min(
            unprocessed_length,
            int(config.max_lookback * self._rate),
            len(audio_bytes),
        )
        if need_to_process_length <= 0:
            return b""
        need_to_process_bytes = audio_bytes[-need_to_process_length:]
        logging.debug(
            "Sending need to process bytes length %s, total audio byte length %s, processed byte length %s ",
            len(need_to_process_bytes),
            self.total_audio_bytes_sent,
            processed_bytes_length,
        )
        return need_to_process_bytes

    def _drain_queued_chunks(self, first_chunk):
        """Drains remaining queued audio chunks up to MAX_DRAIN_BYTES.

        Returns:
            Tuple of (chunks, stop_stream) where stop_stream is True if a None
            sentinel was encountered.
        """
        data = [first_chunk]
        drained_bytes = len(first_chunk)
        while drained_bytes < MAX_DRAIN_BYTES:
            try:
                chunk = self._buff.get(block=False)
            except queue.Empty:
                return data, False
            if chunk is None:
                logging.debug("Remaining chunk is none half close the stream")
                return data, True
            if not chunk:
                continue
            self._decrement_buffer_bytes(len(chunk))
            data.append(chunk)
            drained_bytes += len(chunk)
        return data, False

    def _should_rotate_stream(self) -> bool:
        """Returns True when the current gRPC stream should cleanly half-close."""
        if self.is_final and self.speech_end_offset > SINGLE_STREAM_MAX_DURATION:
            logging.info(
                "Stream running for > 90s (%s ms), closing current stream.",
                self.speech_end_offset,
            )
            return True
        if self._stream_start_monotonic is None:
            return False
        elapsed = time.monotonic() - self._stream_start_monotonic
        if elapsed >= SINGLE_STREAM_HARD_CEILING_SECONDS:
            logging.info(
                "Stream reached hard duration ceiling (%.1fs >= %ss) without "
                "is_final; rotating stream.",
                elapsed,
                SINGLE_STREAM_HARD_CEILING_SECONDS,
            )
            return True
        return False

    def _mark_closed(self) -> None:
        """Marks the stream closed under _lock and wakes wait_for_audio callers."""
        with self._lock:
            self.closed = True
            self._has_audio.set()

    def _next_audio_batch(self, cancel_event=None):
        """Fetches the next batch of buffered audio bytes, or None to stop."""
        while not self.closed and not self.terminate:
            if cancel_event is not None and cancel_event.is_set():
                return None
            if self._should_rotate_stream():
                return None
            try:
                chunk = self._buff.get(block=True, timeout=QUEUE_POLL_TIMEOUT_SECONDS)
            except queue.Empty:
                continue
            if chunk is None:
                logging.debug(
                    "chunk is none half close the stream by stopping generates requests"
                )
                return None
            if not chunk:
                continue
            self._decrement_buffer_bytes(len(chunk))
            data, stop_stream = self._drain_queued_chunks(chunk)
            self._record_audio_chunks(data)
            if stop_stream:
                self._mark_closed()
            return b"".join(data)
        return None

    def generator(self, cancel_event=None):
        """Stream Audio from Genesys Audiohook Monitor to API and to local buffer"""
        if cancel_event is not None and cancel_event.is_set():
            return
        logging.debug("Restart generator")
        self.restart_counter += 1
        self.is_final = False
        self.speech_end_offset = 0
        self._stream_start_monotonic = time.monotonic()
        total_processed_time = self.last_start_time + self.is_final_offset
        processed_bytes_length = int(total_processed_time * self._rate) / 1000
        logging.debug(
            "last start time is %s, is final offset: %s, total processed time %s",
            self.last_start_time,
            self.is_final_offset,
            total_processed_time,
        )
        self.last_start_time = total_processed_time
        self.is_final_offset = 0  # already counted; don't add it again next restart

        lookback_bytes = self._get_lookback_bytes(processed_bytes_length)
        if lookback_bytes:
            try:
                yield lookback_bytes
            except GeneratorExit as e:
                logging.debug(
                    "Generator exit from the need to process step %s", e
                )
                return

        try:
            while not self.closed:
                batch = self._next_audio_batch(cancel_event=cancel_event)
                if batch is None:
                    return
                if batch:
                    yield batch
        except GeneratorExit as e:
            logging.debug("Generator exit after is_final set to true %s", e)
            return
        logging.debug("Stop generator")
