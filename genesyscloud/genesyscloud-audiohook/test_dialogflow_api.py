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

import unittest
from unittest.mock import patch, MagicMock
import os
import secrets
import sys
import threading
import time

# Set required environment variables before audiohook_config is loaded
os.environ['API_KEY'] = secrets.token_urlsafe(8)
os.environ['CONVERSATION_PROFILE_NAME'] = 'projects/fake-project/locations/global/conversationProfiles/fake-profile'
os.environ['GCP_PROJECT_ID'] = 'fake-project'
os.environ['UI_CONNECTOR'] = 'https://fake-ui-connector'
os.environ['REDISHOST'] = 'localhost'
os.environ['REDISPORT'] = '6379'
os.environ.setdefault(
    'REDIS_CA_CERT_PEM',
    '-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----',
)
os.environ.setdefault('REDIS_PASSWORD', 'fake_redis_password')

# Add current dir to path to import dialogflow_api
sys.path.append(os.path.dirname(os.path.realpath(__file__)))

# Mock external modules in sys.modules before dialogflow_api is imported
mock_google = MagicMock()
mock_google_auth = MagicMock()
mock_google_auth.default.return_value = (MagicMock(), 'fake-project')
mock_google.auth = mock_google_auth

mock_google_oauth2 = MagicMock()
mock_google.oauth2 = mock_google_oauth2
mock_google_oauth2_id_token = MagicMock()
mock_google_oauth2.id_token = mock_google_oauth2_id_token

mock_requests = MagicMock()

sys.modules['google'] = mock_google
sys.modules['google.auth'] = mock_google_auth
sys.modules['google.auth.transport'] = MagicMock()
sys.modules['google.auth.transport.requests'] = MagicMock()
sys.modules['google.oauth2'] = mock_google_oauth2
sys.modules['google.oauth2.id_token'] = mock_google_oauth2_id_token
sys.modules['google.api_core'] = MagicMock()
sys.modules['google.api_core.client_options'] = MagicMock()
class _FakeOutOfRange(Exception):
    pass


class _FakeFailedPrecondition(Exception):
    pass


class _FakeResourceExhausted(Exception):
    pass


class _FakeDeadlineExceeded(Exception):
    pass


class _FakeServiceUnavailable(Exception):
    pass


class _FakeAborted(Exception):
    pass


class _FakeCancelled(Exception):
    pass


class _FakeInternalServerError(Exception):
    pass


mock_exceptions = MagicMock()
mock_exceptions.OutOfRange = _FakeOutOfRange
mock_exceptions.FailedPrecondition = _FakeFailedPrecondition
mock_exceptions.ResourceExhausted = _FakeResourceExhausted
mock_exceptions.DeadlineExceeded = _FakeDeadlineExceeded
mock_exceptions.ServiceUnavailable = _FakeServiceUnavailable
mock_exceptions.Aborted = _FakeAborted
mock_exceptions.Cancelled = _FakeCancelled
mock_exceptions.InternalServerError = _FakeInternalServerError
sys.modules['google.api_core.exceptions'] = mock_exceptions
sys.modules['google.cloud'] = MagicMock()
sys.modules['google.cloud.dialogflow_v2beta1'] = MagicMock()
sys.modules['redis'] = MagicMock()
sys.modules['audio_stream'] = MagicMock()
sys.modules['requests'] = mock_requests

import dialogflow_api


class TestDialogflowAPI(unittest.TestCase):

    @patch('requests.post')
    @patch('google.oauth2.id_token.fetch_id_token')
    def test_store_conversation_mapping_success(self, mock_fetch_id_token, mock_post):
        mock_fetch_id_token.return_value = 'fake_id_token'
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_post.return_value = mock_response

        dialogflow_api.store_conversation_mapping('fake_integration_key', 'fake_conversation_name')

        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs['json'], {
            'conversationIntegrationKey': 'fake_integration_key',
            'conversationName': 'fake_conversation_name'
        })
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer fake_id_token')

    @patch('dialogflow_api.logging.warning')
    def test_store_conversation_mapping_empty_key(self, mock_warning):
        dialogflow_api.store_conversation_mapping('', 'fake_conversation_name')
        mock_warning.assert_called_with("Cannot store mapping with empty key or conversation name.")

    @patch('requests.post', side_effect=Exception("Connection refused"))
    @patch('google.oauth2.id_token.fetch_id_token', return_value='fake_id_token')
    @patch('dialogflow_api.logging.error')
    def test_store_conversation_mapping_http_error(self, mock_log_error, mock_token, mock_post):
        dialogflow_api.store_conversation_mapping('fake_key', 'fake_name')
        mock_log_error.assert_called()

    def test_determine_dialogflow_api_endpoint(self):
        self.assertEqual(
            dialogflow_api.determine_dialogflow_api_endpoint('global'),
            'dialogflow.googleapis.com'
        )
        self.assertEqual(
            dialogflow_api.determine_dialogflow_api_endpoint('us-central1'),
            'us-central1-dialogflow.googleapis.com'
        )

    def test_create_conversation_name(self):
        conv_name = dialogflow_api.create_conversation_name(
            'conv-123', 'global', 'fake-project'
        )
        self.assertEqual(
            conv_name,
            'projects/fake-project/locations/global/conversations/conv-123'
        )

    def test_determine_conversation_name_without_location(self):
        self.assertEqual(
            dialogflow_api.determine_conversation_name_without_location(
                'projects/p/locations/global/conversations/c'
            ),
            'projects/p/conversations/c'
        )
        self.assertEqual(
            dialogflow_api.determine_conversation_name_without_location(
                'projects/p/conversations/c'
            ),
            'projects/p/conversations/c'
        )


    @patch('dialogflow_api.logging.warning')
    def test_store_conversation_mapping_empty_name(self, mock_warning):
        dialogflow_api.store_conversation_mapping('fake_key', '')
        mock_warning.assert_called_with("Cannot store mapping with empty key or conversation name.")

    @patch('requests.post')
    @patch('google.oauth2.id_token.fetch_id_token', side_effect=Exception("Metadata server unavailable"))
    @patch('dialogflow_api.logging.warning')
    def test_store_conversation_mapping_id_token_failure(self, mock_warning, mock_token, mock_post):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_post.return_value = mock_response

        dialogflow_api.store_conversation_mapping('fake_key', 'fake_name')
        mock_warning.assert_called()
        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        # Should proceed without Authorization header if token fetch fails
        self.assertNotIn('Authorization', kwargs['headers'])

    def test_find_participant_by_role(self):
        mock_p1 = MagicMock()
        mock_p1.role = 'HUMAN_AGENT'
        mock_p2 = MagicMock()
        mock_p2.role = 'END_USER'

        participants = [mock_p1, mock_p2]

        found_agent = dialogflow_api.find_participant_by_role('HUMAN_AGENT', participants)
        self.assertEqual(found_agent, mock_p1)

        found_user = dialogflow_api.find_participant_by_role('END_USER', participants)
        self.assertEqual(found_user, mock_p2)

        found_none = dialogflow_api.find_participant_by_role('AUTOMATED_AGENT', participants)
        self.assertIsNone(found_none)

    def test_ingest_context_references(self):
        api = dialogflow_api.DialogflowAPI()
        mock_refs = {'gka_search_config': MagicMock()}
        api.ingest_context_references('projects/p/locations/global/conversations/c', mock_refs)
        dialogflow_api.dialogflow.IngestContextReferencesRequest.assert_called_once_with(
            conversation='projects/p/locations/global/conversations/c',
            context_references=mock_refs,
        )
        api.conversations_client.ingest_context_references.assert_called_once()

    def test_analyze_text_content(self):
        api = dialogflow_api.DialogflowAPI()
        dialogflow_api.dialogflow.TextInput.reset_mock()
        api.analyze_text_content(
            'projects/p/locations/global/conversations/c/participants/p1',
            '[CONTEXT FOR SUMMARIZATION ONLY]',
        )
        dialogflow_api.dialogflow.TextInput.assert_called_with(
            text='[CONTEXT FOR SUMMARIZATION ONLY]',
            language_code=dialogflow_api.config.language_code,
        )
        api.analyze_text_content(
            'projects/p/locations/global/conversations/c/participants/p1',
            '[CONTEXT FOR SUMMARIZATION ONLY]',
            language_code='ja-JP',
        )
        dialogflow_api.dialogflow.TextInput.assert_called_with(
            text='[CONTEXT FOR SUMMARIZATION ONLY]',
            language_code='ja-JP',
        )
        api.analyze_text_content(
            'projects/p/locations/global/conversations/c/participants/p1',
            '[CONTEXT FOR SUMMARIZATION ONLY]',
            language_code='   ',
        )
        dialogflow_api.dialogflow.TextInput.assert_called_with(
            text='[CONTEXT FOR SUMMARIZATION ONLY]',
            language_code=dialogflow_api.config.language_code,
        )
        self.assertEqual(api.participants_client.analyze_content.call_count, 3)

    def test_streaming_analyze_content_restarts_on_transient_grpc_errors(self):
        """Immediate transient errors back off (False); long-lived streams restart immediately (True)."""
        api = dialogflow_api.DialogflowAPI()
        mock_stream = MagicMock()
        mock_stream.generator.return_value = iter([b'audio'])
        mock_participant = MagicMock()
        mock_participant.name = 'projects/p/locations/global/conversations/c/participants/p1'
        mock_audio_config = MagicMock()

        for exc_cls in (
            _FakeDeadlineExceeded,
            _FakeServiceUnavailable,
            _FakeAborted,
            _FakeCancelled,
        ):
            # Immediate failure (< MIN_IMMEDIATE_RESTART_DURATION_SECONDS) engages backoff
            with self.subTest(mode='immediate', exception=exc_cls.__name__), \
                 patch('dialogflow_api.time.monotonic', side_effect=[100.0, 100.01]):
                api.participants_client.streaming_analyze_content.side_effect = exc_cls('504 Stream removed')
                self.assertFalse(
                    api.streaming_analyze_content(mock_stream, mock_participant, mock_audio_config)
                )
            # Long-lived stream (>= MIN_IMMEDIATE_RESTART_DURATION_SECONDS) restarts immediately
            with self.subTest(mode='long_lived', exception=exc_cls.__name__), \
                 patch('dialogflow_api.time.monotonic', side_effect=[100.0, 105.0]):
                api.participants_client.streaming_analyze_content.side_effect = exc_cls('504 Stream removed')
                self.assertTrue(
                    api.streaming_analyze_content(mock_stream, mock_participant, mock_audio_config)
                )

        api.participants_client.streaming_analyze_content.side_effect = _FakeInternalServerError('500')
        self.assertFalse(
            api.streaming_analyze_content(mock_stream, mock_participant, mock_audio_config)
        )

    def test_streaming_preserves_speech_end_offset_across_non_recog_and_resets_is_final(self):
        """Non-recognition replies and regressive offsets must not decrease speech_end_offset."""
        class _Dur:
            def __init__(self, sec, usec=0):
                self.seconds = sec
                self.microseconds = usec

        class _Recog:
            def __init__(self, sec, is_final=False):
                self.speech_end_offset = _Dur(sec)
                self.is_final = is_final
                self.transcript = 'hello'

            def __bool__(self):
                return True

        class _EmptyRecog:
            def __init__(self):
                self.speech_end_offset = _Dur(0)
                self.is_final = False
                self.transcript = ''

            def __bool__(self):
                return False

        class _Resp:
            def __init__(self, recog):
                self.recognition_result = recog

        api = dialogflow_api.DialogflowAPI()
        mock_responses = MagicMock()
        mock_responses.__iter__.return_value = iter([
            _Resp(_Recog(45, is_final=True)),
            _Resp(_EmptyRecog()),
            _Resp(_Recog(48, is_final=False)),
            _Resp(_Recog(40, is_final=False)),  # out-of-order lower offset must not regress
        ])
        api.participants_client.streaming_analyze_content.side_effect = None
        api.participants_client.streaming_analyze_content.return_value = mock_responses

        audio_stream = MagicMock(speech_end_offset=0, is_final=False, is_final_offset=0)
        participant = MagicMock()
        participant.role.name = 'END_USER'

        self.assertTrue(
            api.streaming_analyze_content(audio_stream, participant, MagicMock())
        )
        self.assertEqual(audio_stream.speech_end_offset, 48000)
        self.assertEqual(audio_stream.is_final_offset, 45000)
        self.assertFalse(audio_stream.is_final)
        mock_responses.cancel.assert_called_once()
        audio_stream.wake.assert_called_once()

    def test_teardown_barrier_cancels_request_generator_without_half_close(self):
        """Aborting responses cancels and joins the live request generator promptly without trailing empty request."""
        api = dialogflow_api.DialogflowAPI()
        yielded_requests = []
        audio_sent = threading.Event()
        consumer_done = threading.Event()
        unblock_audio = threading.Event()

        def _audio_gen(cancel_event=None):
            yield b'chunk-1'
            unblock_audio.wait(timeout=2.0)
            if cancel_event is not None and cancel_event.is_set():
                return
            yield b'chunk-2'

        audio_stream = MagicMock(speech_end_offset=0, is_final=False, is_final_offset=0)
        audio_stream.generator.side_effect = _audio_gen
        audio_stream.wake.side_effect = unblock_audio.set

        def _fake_rpc(requests):
            def _consume():
                try:
                    for req in requests:
                        yielded_requests.append(req)
                        if len(yielded_requests) == 2:
                            audio_sent.set()
                finally:
                    consumer_done.set()

            threading.Thread(target=_consume, daemon=True).start()
            audio_sent.wait(timeout=2.0)

            class _AbortingResponses:
                def __iter__(self):
                    raise _FakeDeadlineExceeded('220s timeout')

                def cancel(self):
                    pass

            return _AbortingResponses()

        api.participants_client.streaming_analyze_content.side_effect = _fake_rpc
        participant = MagicMock(name='participant')
        participant.name = 'projects/p/locations/global/conversations/c/participants/p1'

        t0 = time.monotonic()
        with patch('dialogflow_api.time.monotonic', side_effect=[10.0, 200.0]):
            result = api.streaming_analyze_content(audio_stream, participant, MagicMock())
        elapsed = time.monotonic() - t0

        self.assertTrue(result)
        self.assertTrue(consumer_done.wait(timeout=1.0))
        self.assertLess(elapsed, 0.4)
        # Only initial config + chunk-1 yielded; no chunk-2 and no trailing empty half-close request
        self.assertEqual(len(yielded_requests), 2)

    def test_maintained_streaming_gates_on_wait_for_audio(self):
        """maintained_streaming_analyze_content does not open gRPC stream while wait_for_audio is False."""
        api = dialogflow_api.DialogflowAPI()
        audio_stream = MagicMock(terminate=False, closed=False)
        calls = {'wait': 0}

        def _wait_for_audio(timeout=1.0):
            calls['wait'] += 1
            if calls['wait'] == 1:
                return False
            audio_stream.terminate = True
            return True

        audio_stream.wait_for_audio.side_effect = _wait_for_audio
        participant = MagicMock()
        participant.role.name = 'END_USER'

        with patch.object(api, 'streaming_analyze_content', return_value=True) as mock_stream_rpc:
            api.maintained_streaming_analyze_content(audio_stream, participant, MagicMock())

        self.assertEqual(calls['wait'], 2)
        mock_stream_rpc.assert_called_once()

    def test_maintained_streaming_guards_none_participant(self):
        """Returns cleanly instead of crashing if participant creation failed."""
        api = dialogflow_api.DialogflowAPI()
        audio_stream = MagicMock(terminate=False, closed=False)
        with patch('dialogflow_api.logging.error') as mock_err:
            api.maintained_streaming_analyze_content(audio_stream, None, MagicMock())
            mock_err.assert_called_once()


if __name__ == '__main__':
    unittest.main()


