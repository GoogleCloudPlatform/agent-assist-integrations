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

import importlib.util
import json
import os
import secrets
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault('API_KEY', secrets.token_urlsafe(8))
os.environ.setdefault(
    'CONVERSATION_PROFILE_NAME',
    'projects/fake-project/locations/asia-northeast1/conversationProfiles/fake-profile',
)
os.environ.setdefault('GCP_PROJECT_ID', 'fake-project')
os.environ.setdefault('UI_CONNECTOR', 'https://fake-ui-connector')
os.environ.setdefault('REDISHOST', 'localhost')
os.environ.setdefault('REDISPORT', '6379')
os.environ.setdefault(
    'REDIS_CA_CERT_PEM',
    '-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----',
)
os.environ.setdefault('REDIS_PASSWORD', secrets.token_urlsafe(12))

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))


class _FakeContextContent:
    class ContentFormat:
        JSON = 'JSON'

    def __init__(self, content, content_format):
        self.content = content
        self.content_format = content_format


class _FakeContextReference:
    ContextContent = _FakeContextContent

    class UpdateMode:
        OVERWRITE = 'OVERWRITE'

    def __init__(self, context_contents, update_mode, language_code):
        self.context_contents = context_contents
        self.update_mode = update_mode
        self.language_code = language_code


class _FakeNotFound(Exception):
    pass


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


# Stub external GCP/WebSocket packages consistently with test_audiohook_auth.py
# so unittest discover passes in any module import order.
_mock_google = MagicMock()
_mock_google_auth = MagicMock()
_mock_google_auth.default.return_value = (MagicMock(), 'fake-project')
_mock_google.auth = _mock_google_auth

_mock_google_cloud = MagicMock()
_mock_df = MagicMock()
_mock_df.Conversation.ContextReference = _FakeContextReference
_mock_google_cloud.dialogflow_v2beta1 = _mock_df

_mock_exceptions = MagicMock()
_mock_exceptions.NotFound = _FakeNotFound
_mock_exceptions.OutOfRange = _FakeOutOfRange
_mock_exceptions.FailedPrecondition = _FakeFailedPrecondition
_mock_exceptions.ResourceExhausted = _FakeResourceExhausted
_mock_exceptions.DeadlineExceeded = _FakeDeadlineExceeded
_mock_exceptions.ServiceUnavailable = _FakeServiceUnavailable
_mock_exceptions.Aborted = _FakeAborted
_mock_exceptions.Cancelled = _FakeCancelled
_mock_exceptions.InternalServerError = _FakeInternalServerError

_mock_flask_sock = MagicMock()
_mock_flask_sock.Sock.return_value.route.side_effect = lambda *a, **kw: (lambda f: f)

for _mod, _val in [
    ('google', _mock_google),
    ('google.auth', _mock_google_auth),
    ('google.auth.transport', MagicMock()),
    ('google.auth.transport.requests', MagicMock()),
    ('google.oauth2', MagicMock()),
    ('google.oauth2.id_token', MagicMock()),
    ('google.api_core', MagicMock()),
    ('google.api_core.client_options', MagicMock()),
    ('google.api_core.exceptions', _mock_exceptions),
    ('google.cloud', _mock_google_cloud),
    ('google.cloud.dialogflow_v2beta1', _mock_df),
    ('redis', MagicMock()),
    ('flask_sock', _mock_flask_sock),
    ('requests', MagicMock()),
]:
    sys.modules.setdefault(_mod, _val)

for _opt_mod in ('flask', 'simple_websocket', 'numpy'):
    if _opt_mod not in sys.modules and importlib.util.find_spec(_opt_mod) is None:
        sys.modules[_opt_mod] = MagicMock()

import audiohook_blueprint  # noqa: E402
import audiohook_config  # noqa: E402


class TestGkaSearchConfig(unittest.TestCase):

    def setUp(self):
        self._orig_ds_id = audiohook_blueprint.config.datastore_id
        self._orig_ds_loc = audiohook_blueprint.config.datastore_location
        self._orig_proj_id = audiohook_blueprint.config.project_id
        self._orig_proj_num = audiohook_blueprint.config.project_number
        self._orig_lang = audiohook_blueprint.config.language_code
        self._orig_boost_specs = list(audiohook_blueprint.config.gka_boost_specs)
        self._orig_loc_id = audiohook_blueprint.location_id
        self._orig_project = audiohook_blueprint.project
        audiohook_blueprint.config.gka_boost_specs = []
        audiohook_config._cached_project_number = None
        audiohook_config._last_metadata_failure_ts = None

        ctx_patcher = patch.object(
            audiohook_blueprint.dialogflow.Conversation,
            'ContextReference',
            _FakeContextReference,
        )
        ctx_patcher.start()
        self.addCleanup(ctx_patcher.stop)

    def tearDown(self):
        audiohook_blueprint.config.datastore_id = self._orig_ds_id
        audiohook_blueprint.config.datastore_location = self._orig_ds_loc
        audiohook_blueprint.config.project_id = self._orig_proj_id
        audiohook_blueprint.config.project_number = self._orig_proj_num
        audiohook_blueprint.config.language_code = self._orig_lang
        audiohook_blueprint.config.gka_boost_specs = self._orig_boost_specs
        audiohook_blueprint.location_id = self._orig_loc_id
        audiohook_blueprint.project = self._orig_project
        audiohook_config._cached_project_number = None
        audiohook_config._last_metadata_failure_ts = None

    def test_resolve_effective_language_code_precedence_and_auto_skip(self):
        audiohook_blueprint.config.language_code = 'ja'

        profile_with_lang = SimpleNamespace(
            language_code='ja-JP',
            stt_config=SimpleNamespace(language_code='en-US'),
        )
        self.assertEqual(
            audiohook_blueprint.resolve_effective_language_code(profile_with_lang),
            'ja-JP',
        )

        profile_with_stt_only = SimpleNamespace(
            language_code='',
            stt_config=SimpleNamespace(language_code='ja-JP'),
        )
        self.assertEqual(
            audiohook_blueprint.resolve_effective_language_code(profile_with_stt_only),
            'ja-JP',
        )

        # Chirp auto-detect 'auto' should be skipped in favor of explicit config fallback
        profile_auto = SimpleNamespace(
            language_code='auto',
            stt_config=SimpleNamespace(language_code='AUTO'),
        )
        self.assertEqual(
            audiohook_blueprint.resolve_effective_language_code(profile_auto),
            'ja',
        )

        profile_without_lang = SimpleNamespace(language_code=None, stt_config=None)
        self.assertEqual(
            audiohook_blueprint.resolve_effective_language_code(profile_without_lang),
            'ja',
        )

        # MagicMock attributes should not leak into language_code
        self.assertEqual(
            audiohook_blueprint.resolve_effective_language_code(MagicMock()),
            'ja',
        )

    def test_build_datastore_names_defaults_regional_location_to_global_and_emits_dual_uris(self):
        audiohook_blueprint.config.datastore_id = 'sample-kb-datastore'
        audiohook_blueprint.config.datastore_location = None
        audiohook_blueprint.config.project_id = 'my-gcp-project'
        audiohook_blueprint.config.project_number = '123456789012'
        audiohook_blueprint.location_id = 'asia-northeast1'

        names = audiohook_blueprint.build_datastore_names()
        self.assertEqual(
            names,
            [
                'projects/123456789012/locations/global/collections/default_collection/dataStores/sample-kb-datastore',
                'projects/my-gcp-project/locations/global/collections/default_collection/dataStores/sample-kb-datastore',
            ],
        )
        self.assertEqual(audiohook_blueprint.build_datastore_name(), names[0])

    def test_build_datastore_names_handles_explicit_multi_region_full_and_cross_project_paths(self):
        audiohook_blueprint.config.project_id = 'my-proj'
        audiohook_blueprint.config.project_number = '123456789012'

        audiohook_blueprint.config.datastore_id = 'my-ds'
        audiohook_blueprint.config.datastore_location = 'eu'
        self.assertEqual(
            audiohook_blueprint.build_datastore_names(),
            [
                'projects/123456789012/locations/eu/collections/default_collection/dataStores/my-ds',
                'projects/my-proj/locations/eu/collections/default_collection/dataStores/my-ds',
            ],
        )

        # Local full resource path expands to both numeric and project-id variants
        audiohook_blueprint.config.datastore_id = (
            'projects/my-proj/locations/us/collections/default_collection/dataStores/custom-ds'
        )
        self.assertEqual(
            audiohook_blueprint.build_datastore_names(),
            [
                'projects/123456789012/locations/us/collections/default_collection/dataStores/custom-ds',
                'projects/my-proj/locations/us/collections/default_collection/dataStores/custom-ds',
            ],
        )

        # Cross-project full resource path MUST NOT be rewritten to local project
        cross_proj_uri = (
            'projects/shared-kb-proj/locations/global/collections/default_collection/dataStores/shared-ds'
        )
        audiohook_blueprint.config.datastore_id = cross_proj_uri
        self.assertEqual(audiohook_blueprint.build_datastore_names(), [cross_proj_uri])

        # Empty / whitespace / malformed inputs
        for empty_val in (None, '', '   '):
            audiohook_blueprint.config.datastore_id = empty_val
            self.assertEqual(audiohook_blueprint.build_datastore_names(), [])
            self.assertEqual(audiohook_blueprint.build_datastore_name(), '')

        audiohook_blueprint.config.datastore_id = 'projects/invalid-path'
        self.assertEqual(audiohook_blueprint.build_datastore_names(), ['projects/invalid-path'])

    def test_build_datastore_names_without_project_number(self):
        audiohook_blueprint.config.datastore_id = 'my-ds'
        audiohook_blueprint.config.datastore_location = None
        audiohook_blueprint.config.project_id = 'my-proj'
        audiohook_blueprint.config.project_number = None
        audiohook_blueprint.location_id = 'us'

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('K_SERVICE', None)
            self.assertEqual(
                audiohook_blueprint.build_datastore_names(),
                [
                    'projects/my-proj/locations/us/collections/default_collection/dataStores/my-ds',
                ],
            )

    def test_get_project_number_cloud_run_metadata_fallback_and_retry_cooldown(self):
        audiohook_blueprint.config.project_number = None
        fake_resp = MagicMock()
        fake_resp.read.return_value = b'987654321098\n'
        fake_resp.__enter__.return_value = fake_resp

        with patch.dict(os.environ, {'K_SERVICE': 'audiohook-service'}):
            # Transient error does not permanently poison cache; retries after cooldown
            with patch(
                'audiohook_config.urllib.request.urlopen',
                side_effect=[TimeoutError('transient'), fake_resp],
            ) as mock_open:
                with patch('audiohook_config.time.monotonic', side_effect=[100.0, 110.0, 200.0]):
                    self.assertIsNone(audiohook_config.get_project_number())
                    # Within 60s cooldown -> skips HTTP call
                    self.assertIsNone(audiohook_config.get_project_number())
                    self.assertEqual(mock_open.call_count, 1)
                    # After 60s cooldown -> retries and caches numeric ID permanently
                    self.assertEqual(audiohook_config.get_project_number(), '987654321098')
                    self.assertEqual(audiohook_config.get_project_number(), '987654321098')
                    self.assertEqual(mock_open.call_count, 2)

    def test_build_gka_search_context_references_uses_lowercase_lob_and_profile_language(self):
        audiohook_blueprint.config.datastore_id = 'sample-kb-datastore'
        audiohook_blueprint.config.datastore_location = 'global'
        audiohook_blueprint.config.project_id = 'my-gcp-project'
        audiohook_blueprint.config.project_number = '123456789012'
        audiohook_blueprint.config.language_code = 'ja'

        lob_filter, refs = audiohook_blueprint.build_gka_search_context_references(
            'Sales', language_code='ja-JP'
        )
        self.assertEqual(lob_filter, 'lob: ANY("sales")')
        ctx_ref = refs['gka_search_config']
        self.assertEqual(ctx_ref.language_code, 'ja-JP')
        self.assertEqual(ctx_ref.update_mode, 'OVERWRITE')
        payload = json.loads(ctx_ref.context_contents[0].content)
        self.assertEqual(
            payload,
            {
                'filterSpecs': [
                    {
                        'dataStores': [
                            'projects/123456789012/locations/global/collections/default_collection/dataStores/sample-kb-datastore',
                            'projects/my-gcp-project/locations/global/collections/default_collection/dataStores/sample-kb-datastore',
                        ],
                        'filter': 'lob: ANY("sales")',
                    }
                ]
            },
        )
        self.assertNotIn('boostSpecs', payload)

    def test_process_open_conversation_wires_profile_language_and_skips_blank_datastore(self):
        audiohook_blueprint.config.datastore_id = 'sample-kb-datastore'
        audiohook_blueprint.config.datastore_location = None
        audiohook_blueprint.config.project_id = 'my-gcp-project'
        audiohook_blueprint.config.project_number = '123456789012'
        audiohook_blueprint.config.language_code = 'ja'
        audiohook_blueprint.location_id = 'asia-northeast1'

        fake_profile = SimpleNamespace(
            language_code='ja-JP',
            stt_config=SimpleNamespace(language_code='ja-JP'),
        )
        mock_api = MagicMock()
        mock_api.get_conversation_profile.return_value = fake_profile
        mock_api.get_conversation.side_effect = _FakeNotFound('missing')
        mock_agent_part = SimpleNamespace(name='projects/my-gcp-project/locations/asia-northeast1/conversations/a1/participants/p1')
        mock_api.list_participant.return_value = []
        mock_api.create_participant.side_effect = [mock_agent_part, SimpleNamespace(name='p2')]

        with patch.object(audiohook_blueprint, 'NotFound', _FakeNotFound), \
             patch.object(audiohook_blueprint, 'store_conversation_mapping'), \
             patch.object(audiohook_blueprint, 'Thread') as mock_thread, \
             patch.dict(
                 audiohook_blueprint.config.queue_config,
                 {'Sales': {'lob': 'Sales', 'conversation_profile': audiohook_blueprint.config.conversation_profile_name}},
             ):
            mock_thread.return_value = MagicMock()
            audiohook_blueprint.process_open_conversation_message(
                conversation_id='conv-1',
                parameters={'customConfig': {'lob': 'Sales'}},
                dialogflow_api=mock_api,
                agent_stream=MagicMock(),
                customer_stream=MagicMock(),
                ws=MagicMock(),
                audiohook=MagicMock(create_opened_message=lambda: {'type': 'opened'}),
            )

        # Verify ingest_context_references received ja-JP and dual URIs
        mock_api.ingest_context_references.assert_called_once()
        _, ctx_refs = mock_api.ingest_context_references.call_args[0]
        self.assertEqual(ctx_refs['gka_search_config'].language_code, 'ja-JP')
        # Verify Message #0 analyze_text_content also received ja-JP
        mock_api.analyze_text_content.assert_called_once()
        self.assertEqual(mock_api.analyze_text_content.call_args[1]['language_code'], 'ja-JP')

        # Whitespace-only DATASTORE_ID must skip ingest_context_references cleanly
        audiohook_blueprint.config.datastore_id = '   '
        mock_api.ingest_context_references.reset_mock()
        mock_api.create_participant.side_effect = [mock_agent_part, SimpleNamespace(name='p2')]
        with patch.object(audiohook_blueprint, 'NotFound', _FakeNotFound), \
             patch.object(audiohook_blueprint, 'store_conversation_mapping'), \
             patch.object(audiohook_blueprint, 'Thread') as mock_thread:
            mock_thread.return_value = MagicMock()
            audiohook_blueprint.process_open_conversation_message(
                conversation_id='conv-2',
                parameters={},
                dialogflow_api=mock_api,
                agent_stream=MagicMock(),
                customer_stream=MagicMock(),
                ws=MagicMock(),
                audiohook=MagicMock(create_opened_message=lambda: {'type': 'opened'}),
            )
        mock_api.ingest_context_references.assert_not_called()

    def test_parse_gka_boost_specs_validates_and_rejects_bad_entries(self):
        self.assertEqual(audiohook_config.parse_gka_boost_specs(''), [])
        self.assertEqual(audiohook_config.parse_gka_boost_specs('not-json'), [])
        self.assertEqual(audiohook_config.parse_gka_boost_specs('{"condition":"a","boost":0.5}'), [])

        mixed = json.dumps([
            {'condition': ' archived: ANY("true") ', 'boost': -0.2},
            {'condition': 'priority: ANY("high")', 'boost': 1},
            {'condition': 'bad_bool_true', 'boost': True},
            {'condition': 'bad_bool_false', 'boost': False},
            {'condition': 'bad_zero', 'boost': 0.0},
            {'condition': 'bad_high', 'boost': 1.5},
            {'condition': 'bad_low', 'boost': -1.1},
            {'condition': '   ', 'boost': 0.3},
            {'condition': 123, 'boost': 0.3},
            'not-a-dict',
        ])
        self.assertEqual(
            audiohook_config.parse_gka_boost_specs(mixed),
            [
                {'condition': 'archived: ANY("true")', 'boost': -0.2},
                {'condition': 'priority: ANY("high")', 'boost': 1.0},
            ],
        )

        # NaN / Infinity / huge int OverflowError must be rejected safely
        nan_json = '[{"condition": "status: ANY(\\"old\\")", "boost": NaN}, {"condition": "x", "boost": Infinity}]'
        self.assertEqual(audiohook_config.parse_gka_boost_specs(nan_json), [])
        huge_int_json = '[{"condition": "x", "boost": ' + ('9' * 400) + '}]'
        self.assertEqual(audiohook_config.parse_gka_boost_specs(huge_int_json), [])

        # Reads os.environ["GKA_BOOST_SPECS_JSON"] when raw_json is omitted
        with patch.dict(
            os.environ,
            {'GKA_BOOST_SPECS_JSON': '[{"condition": "archived: ANY(\\"true\\")", "boost": -0.3}]'},
        ):
            self.assertEqual(
                audiohook_config.parse_gka_boost_specs(),
                [{'condition': 'archived: ANY("true")', 'boost': -0.3}],
            )

    def test_get_project_number_rejects_non_numeric_env_and_metadata(self):
        audiohook_blueprint.config.project_number = 'not-a-number'
        fake_bad_resp = MagicMock()
        fake_bad_resp.read.return_value = b'non-numeric-meta\n'
        fake_bad_resp.__enter__.return_value = fake_bad_resp

        with patch.dict(os.environ, {'K_SERVICE': 'audiohook-service'}):
            with patch('audiohook_config.urllib.request.urlopen', return_value=fake_bad_resp):
                self.assertIsNone(audiohook_config.get_project_number())

    def test_resolve_full_datastore_uri_with_numeric_project_expands_to_project_id(self):
        audiohook_blueprint.config.project_id = 'my-proj'
        audiohook_blueprint.config.project_number = '123456789012'
        audiohook_blueprint.config.datastore_id = (
            'projects/123456789012/locations/global/collections/default_collection/dataStores/num-ds'
        )
        self.assertEqual(
            audiohook_blueprint.build_datastore_names(),
            [
                'projects/123456789012/locations/global/collections/default_collection/dataStores/num-ds',
                'projects/my-proj/locations/global/collections/default_collection/dataStores/num-ds',
            ],
        )

    def test_maybe_ingest_skips_default_lob_without_boost_and_warns_when_no_uris(self):
        mock_api = MagicMock()
        audiohook_blueprint.config.datastore_id = 'sample-ds'
        audiohook_blueprint.config.project_id = 'my-proj'
        audiohook_blueprint.config.project_number = '123456789012'
        audiohook_blueprint.config.gka_boost_specs = []

        audiohook_blueprint._maybe_ingest_gka_search_config(
            mock_api, 'projects/my-proj/locations/us/conversations/c1', 'default', 'en-US'
        )
        mock_api.ingest_context_references.assert_not_called()

        # No project ID or number -> no valid datastore URIs -> warns and skips
        audiohook_blueprint.config.project_id = ''
        audiohook_blueprint.config.project_number = None
        audiohook_blueprint.project = ''
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('K_SERVICE', None)
            with patch.object(audiohook_blueprint.logging, 'warning') as mock_warn:
                audiohook_blueprint._maybe_ingest_gka_search_config(
                    mock_api, 'projects/my-proj/locations/us/conversations/c2', 'sales', 'en-US'
                )
                mock_warn.assert_called_once()
        mock_api.ingest_context_references.assert_not_called()

    def test_build_gka_search_context_references_boost_specs_and_datastore_passthrough(self):
        audiohook_blueprint.config.gka_boost_specs = [
            {'condition': 'archived: ANY("true")', 'boost': -0.2}
        ]
        precomputed = [
            'projects/123456789012/locations/global/collections/default_collection/dataStores/ds-a',
        ]
        with patch.object(audiohook_blueprint, 'build_datastore_names') as mock_build_ds:
            lob_filter, refs = audiohook_blueprint.build_gka_search_context_references(
                'Support', language_code='en-US', datastore_names=precomputed
            )
            mock_build_ds.assert_not_called()

        self.assertEqual(lob_filter, 'lob: ANY("support")')
        payload = json.loads(refs['gka_search_config'].context_contents[0].content)
        self.assertEqual(
            payload,
            {
                'filterSpecs': [
                    {'dataStores': precomputed, 'filter': 'lob: ANY("support")'}
                ],
                'boostSpecs': [
                    {
                        'dataStores': precomputed,
                        'spec': [
                            {
                                'conditionBoostSpecs': [
                                    {'condition': 'archived: ANY("true")', 'boost': -0.2}
                                ]
                            }
                        ],
                    }
                ],
            },
        )

    def test_default_lob_omits_filter_specs_and_preserves_boost_specs(self):
        precomputed = [
            'projects/123456789012/locations/global/collections/default_collection/dataStores/ds-a',
        ]
        # No boost specs + default LOB -> empty dict (skip ingestion cleanly)
        audiohook_blueprint.config.gka_boost_specs = []
        lob_filter, refs = audiohook_blueprint.build_gka_search_context_references(
            'default', language_code='en-US', datastore_names=precomputed
        )
        self.assertIsNone(lob_filter)
        self.assertEqual(refs, {})

        # With boost specs + default LOB -> boostSpecs only, no bogus lob: ANY("default") filter
        audiohook_blueprint.config.gka_boost_specs = [
            {'condition': 'archived: ANY("true")', 'boost': -0.2}
        ]
        lob_filter, refs = audiohook_blueprint.build_gka_search_context_references(
            'DEFAULT', language_code='en-US', datastore_names=precomputed
        )
        self.assertIsNone(lob_filter)
        payload = json.loads(refs['gka_search_config'].context_contents[0].content)
        self.assertNotIn('filterSpecs', payload)
        self.assertEqual(
            payload['boostSpecs'],
            [
                {
                    'dataStores': precomputed,
                    'spec': [
                        {
                            'conditionBoostSpecs': [
                                {'condition': 'archived: ANY("true")', 'boost': -0.2}
                            ]
                        }
                    ],
                }
            ],
        )


if __name__ == '__main__':
    unittest.main()
