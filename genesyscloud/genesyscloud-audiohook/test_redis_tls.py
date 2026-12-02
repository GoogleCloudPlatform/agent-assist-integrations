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
"""Unit tests for Redis TLS progressive enhancement in audiohook."""

import os
import secrets
import ssl
import sys
import tempfile
import unittest
from unittest.mock import MagicMock

os.environ.setdefault('API_KEY', secrets.token_urlsafe(8))
os.environ.setdefault(
    'CONVERSATION_PROFILE_NAME',
    'projects/fake-project/locations/global/conversationProfiles/fake-profile',
)
os.environ.setdefault('GCP_PROJECT_ID', 'fake-project')
os.environ.setdefault('UI_CONNECTOR', 'https://fake-ui-connector')
os.environ.setdefault('REDISHOST', 'localhost')
os.environ.setdefault('REDISPORT', '6378')
os.environ.setdefault(
    'REDIS_CA_CERT_PEM',
    '-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----',
)
os.environ.setdefault('REDIS_PASSWORD', 'fake_redis_password')

sys.path.append(os.path.dirname(os.path.realpath(__file__)))

mock_google = MagicMock()
mock_google_auth = MagicMock()
mock_google_auth.default.return_value = (MagicMock(), 'fake-project')
mock_google.auth = mock_google_auth
sys.modules.setdefault('google', mock_google)
sys.modules.setdefault('google.auth', mock_google_auth)
sys.modules.setdefault('google.api_core', MagicMock())
sys.modules.setdefault('google.api_core.client_options', MagicMock())
sys.modules.setdefault('google.api_core.exceptions', MagicMock())
sys.modules.setdefault('google.cloud', MagicMock())
sys.modules.setdefault('google.cloud.dialogflow_v2beta1', MagicMock())
sys.modules.setdefault('redis', MagicMock())
sys.modules.setdefault('audio_stream', MagicMock())

import audiohook_config  # pylint: disable=wrong-import-position
import dialogflow_api  # pylint: disable=wrong-import-position


class TestRedisTls(unittest.TestCase):
    """Tests for Memorystore Redis TLS 1.2+ and AUTH configuration."""

    def test_config_defaults(self):
        """Verifies Redis TLS and AUTH secret paths in AudiohookConfig."""
        self.assertEqual(
            audiohook_config.config.redis_ca_cert_path,
            '/secret/redis/redis_ca_cert.pem',
        )
        self.assertEqual(
            audiohook_config.config.redis_password_path,
            '/secret/redis-auth/redis_password',
        )

    def test_get_redis_tls_kwargs(self):
        """Verifies Redis TLS enforces TLS 1.2+ with CA verification."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.pem') as ca_file:
            ca_file.write(
                '-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----\n'
            )
            ca_file.flush()
            self.assertEqual(
                dialogflow_api.get_redis_tls_kwargs(ca_file.name, ''),
                {
                    'ssl': True,
                    'ssl_cert_reqs': 'required',
                    'ssl_min_version': ssl.TLSVersion.TLSv1_2,
                    'ssl_ca_certs': ca_file.name,
                },
            )

        self.assertEqual(
            dialogflow_api.get_redis_tls_kwargs(
                '/nonexistent/redis_ca_cert.pem',
                ('-----BEGIN CERTIFICATE-----\\nFAKE\\n'
                 '-----END CERTIFICATE-----'),
            ),
            {
                'ssl': True,
                'ssl_cert_reqs': 'required',
                'ssl_min_version': ssl.TLSVersion.TLSv1_2,
                'ssl_ca_data': ('-----BEGIN CERTIFICATE-----\nFAKE\n'
                                '-----END CERTIFICATE-----'),
            },
        )

        with self.assertRaises(ValueError):
            dialogflow_api.get_redis_tls_kwargs(
                '/nonexistent/redis_ca_cert.pem', '')

    def test_get_redis_auth_kwargs(self):
        """Verifies Redis AUTH supports file or env password and fails closed."""
        self.assertEqual(
            dialogflow_api.get_redis_auth_kwargs(
                '/nonexistent/redis_password', 'env-secret'),
            {'password': 'env-secret'},
        )

        with tempfile.NamedTemporaryFile(mode='w') as auth_file:
            auth_file.write('file-secret\n')
            auth_file.flush()
            self.assertEqual(
                dialogflow_api.get_redis_auth_kwargs(
                    auth_file.name, 'env-secret'),
                {'password': 'file-secret'},
            )

        with self.assertRaises(ValueError):
            dialogflow_api.get_redis_auth_kwargs(
                '/nonexistent/redis_password', '')


if __name__ == '__main__':
    unittest.main()
