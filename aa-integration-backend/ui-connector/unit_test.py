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
"""Unit tests for the UI Connector SocketIO events and REST APIs."""

# pylint: disable=wrong-import-position,protected-access,broad-exception-caught
# pylint: disable=unspecified-encoding,line-too-long,missing-function-docstring,missing-class-docstring

import base64
from datetime import datetime, timezone, timedelta
import gzip
import hashlib
import hmac
import json
import jwt
import os
import secrets
import ssl
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.append(os.path.dirname(os.path.realpath(__file__)))
_SERVER_ID = "fake_server_id"
_PROJECT_ID = "fake_project_id"
_LOCATION = "global"
_TEST_JWT_TOKEN_MATERIAL = secrets.token_urlsafe(24)

os.environ.setdefault("GCP_PROJECT_ID", _PROJECT_ID)
os.environ.setdefault("LOGGING_FILE", "/tmp/test.log")
os.environ.setdefault("JWT_SECRET_KEY_PATH", "/tmp/jwt_secret_key")
os.environ["JWT_SECRET_KEY"] = _TEST_JWT_TOKEN_MATERIAL
os.environ.setdefault(
    "REDIS_CA_CERT_PEM",
    "-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----",
)
os.environ.setdefault("REDIS_PASSWORD", "fake_redis_password")
try:
    with open("/tmp/jwt_secret_key", "w", encoding="utf-8") as _f:
        _f.write(_TEST_JWT_TOKEN_MATERIAL)
except Exception:
    pass

# Mock redis library before importing main to prevent actual connections during unit tests
mock_redis = MagicMock()
mock_pubsub = MagicMock()
mock_redis.StrictRedis.return_value.pubsub.return_value = mock_pubsub
sys.modules["redis"] = mock_redis

import google.auth

google.auth.default = MagicMock(return_value=(MagicMock(), _PROJECT_ID))

import auth
import dialogflow
import main
from main import app, redis_pubsub_handler, socketio
import webchannel  # pylint: disable=unused-import


def get_conversation_profile_name(conversation_profile_id):
    return ("projects/"
            f"{_PROJECT_ID}/locations/{_LOCATION}/"
            f"conversationProfiles/{conversation_profile_id}")


def get_conversation_name(conversation_id):
    return ("projects/"
            f"{_PROJECT_ID}/locations/{_LOCATION}/"
            f"conversations/{conversation_id}")


def get_conversation_name_without_location(conversation_id):
    return f"projects/{_PROJECT_ID}/conversations/{conversation_id}"


class FakeRawHTTPResponse:

    def __init__(self, data):
        self.data = data


class TestSocketIO(unittest.TestCase):
    """Unit tests for APIs related to SocketIO events."""

    def setUp(self):
        self.valid_jwt = main.generate_jwt()
        self.server_id = _SERVER_ID

    def tearDown(self):
        pass

    @patch("main.redis_client.delete")
    def test_connect(self, unused_mock_delete):
        """Establishes websocket connection with valid JWT."""
        client1 = socketio.test_client(app, auth={"token": self.valid_jwt})
        client2 = socketio.test_client(app, auth={"token": self.valid_jwt})
        self.assertTrue(client1.is_connected())
        self.assertTrue(client2.is_connected())
        self.assertNotEqual(client1.eio_sid, client2.eio_sid)
        client1.disconnect()
        self.assertFalse(client1.is_connected())
        self.assertTrue(client2.is_connected())
        client2.disconnect()
        self.assertFalse(client2.is_connected())

    def test_connect_failure(self):
        """Tries to establish websocket connection without valid JWT."""
        client = socketio.test_client(app, auth={"token": "invalid_jwt"})
        self.assertFalse(client.is_connected())

    def test_connect_failure_none_token(self):
        """Refuses websocket connection when auth token is None."""
        client = socketio.test_client(app, auth={"token": None})
        self.assertFalse(client.is_connected())

    def test_connect_failure_does_not_broadcast(self):
        """Refusing one client does not notify other connected clients."""
        healthy_client = socketio.test_client(app,
                                              auth={"token": self.valid_jwt})
        healthy_client.get_received()
        refused_client = socketio.test_client(app,
                                              auth={"token": "invalid_jwt"})
        self.assertFalse(refused_client.is_connected())
        self.assertTrue(healthy_client.is_connected())
        self.assertEqual(healthy_client.get_received(), [])
        healthy_client.disconnect()

    @patch("main.socketio.emit")
    def test_connect_failure_scopes_emit(self, mock_emit):
        """Scopes the unauthenticated emit to the refused client."""
        with app.test_request_context():
            main.request.sid = "test-sid"
            with self.assertRaises(main.SocketConnectionRefusedError) as ctx:
                main.connect({"token": "invalid_jwt"})
        mock_emit.assert_called_once_with("unauthenticated", to="test-sid")
        self.assertEqual(
            ctx.exception.error_args,
            {
                "message": "authentication failed",
            },
        )

    def test_disconnect(self):
        """Disconnects websocket connection."""
        client = socketio.test_client(app, auth={"token": self.valid_jwt})
        client.disconnect()
        self.assertFalse(client.is_connected())

    @patch("main.redis_client.pipeline")
    def test_join_conversation(self, mock_pipeline):
        """Joins socketio room specified by conversation name."""
        conversation1 = get_conversation_name("conversation_001")
        conversation2 = get_conversation_name("conversation_002")
        conversation1_without_location = (
            get_conversation_name_without_location("conversation_001"))
        conversation2_without_location = (
            get_conversation_name_without_location("conversation_002"))
        servers_key1 = main.get_conversation_servers_key(
            conversation1_without_location)
        servers_key2 = main.get_conversation_servers_key(
            conversation2_without_location)
        mock_pipe = mock_pipeline.return_value
        # Sets client1 and client2 to join different rooms
        client1 = socketio.test_client(app, auth={"token": self.valid_jwt})
        client2 = socketio.test_client(app, auth={"token": self.valid_jwt})
        client1.get_received()
        client2.get_received()
        ack1, data1 = client1.emit("join-conversation",
                                   conversation1,
                                   callback=True)
        self.assertTrue(ack1)
        self.assertEqual(data1, conversation1_without_location)
        mock_pipe.sadd.assert_called_with(servers_key1, main.SERVER_ID)
        mock_pipe.expire.assert_called_with(
            servers_key1, main.config.CONVERSATION_ROUTING_TTL_SECONDS)
        self.assertEqual(mock_pipe.execute.call_count, 1)
        ack2, data2 = client2.emit("join-conversation",
                                   conversation2,
                                   callback=True)
        self.assertTrue(ack2)
        self.assertEqual(data2, conversation2_without_location)
        mock_pipe.sadd.assert_called_with(servers_key2, main.SERVER_ID)
        mock_pipe.expire.assert_called_with(
            servers_key2, main.config.CONVERSATION_ROUTING_TTL_SECONDS)
        self.assertEqual(mock_pipe.execute.call_count, 2)
        # Sends data to one room
        data = {"data": "fake_data"}
        socketio.emit(
            "conversation-lifecycle-event",
            data,
            to=conversation1_without_location,
        )
        received = client1.get_received()
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["name"],
                         "conversation-lifecycle-event")  # event name
        self.assertEqual(received[0]["args"], [data])
        received = client2.get_received()
        self.assertEqual(len(received), 0)
        client1.disconnect()
        client2.disconnect()

    @patch("main.redis_client")
    def test_disconnect_does_not_touch_redis(self, mock_redis_client):
        """Keeps conversation routing in Redis when a socket disconnects."""
        client = socketio.test_client(app, auth={"token": self.valid_jwt})
        client.emit("join-conversation",
                    get_conversation_name("conversation_003"),
                    callback=True)
        mock_redis_client.reset_mock()
        client.disconnect()
        self.assertEqual(mock_redis_client.method_calls, [])

    @patch("main.redis_client.srem")
    @patch("main.redis_client.pipeline")
    def test_leave_keeps_server_when_room_shared(self, unused_mock_pipeline,
                                                 mock_srem):
        """Removes this instance only after its last local socket leaves."""
        conversation = get_conversation_name("conversation_004")
        servers_key = main.get_conversation_servers_key(
            get_conversation_name_without_location("conversation_004"))
        client1 = socketio.test_client(app, auth={"token": self.valid_jwt})
        client2 = socketio.test_client(app, auth={"token": self.valid_jwt})
        client1.emit("join-conversation", conversation, callback=True)
        client2.emit("join-conversation", conversation, callback=True)
        client1.emit("leave-conversation", conversation, callback=True)
        mock_srem.assert_not_called()
        client2.emit("leave-conversation", conversation, callback=True)
        mock_srem.assert_called_once_with(servers_key, main.SERVER_ID)
        client1.disconnect()
        client2.disconnect()

    def test_get_conversation_servers_key(self):
        """Builds the routing set key from a conversation name."""
        self.assertEqual(
            main.get_conversation_servers_key("projects/p/conversations/c"),
            "projects/p/conversations/c:servers",
        )

    def test_join_and_leave_rejects_invalid_conversation_name(self):
        """Rejects malformed conversation resource names in join and leave."""
        client = socketio.test_client(app, auth={"token": self.valid_jwt})
        for bad_name in ("not-a-resource", "projects/p/conversations/bad/extra",
                         123):
            ack_join, msg_join = client.emit("join-conversation",
                                             bad_name,
                                             callback=True)
            self.assertFalse(ack_join)
            self.assertEqual(msg_join, "invalid conversation name")
            ack_leave, msg_leave = client.emit("leave-conversation",
                                               bad_name,
                                               callback=True)
            self.assertFalse(ack_leave)
            self.assertEqual(msg_leave, "invalid conversation name")
        client.disconnect()

    @patch("main.redis_client.pipeline")
    def test_leave_rejects_non_member_socket_and_allows_multi_agent_join(
            self, unused_mock_pipeline):
        """Prevents a non-member socket from leaving while allowing multi-agent join."""
        agent1_jwt = main.generate_jwt(
            {"gcp_agent_assist_user": "agent1@example.com"})
        agent2_jwt = main.generate_jwt(
            {"gcp_agent_assist_user": "agent2@example.com"})
        conversation = get_conversation_name("shared_conv_001")
        conv_no_loc = get_conversation_name_without_location("shared_conv_001")

        agent1_client = socketio.test_client(app, auth={"token": agent1_jwt})
        agent2_client = socketio.test_client(app, auth={"token": agent2_jwt})

        ack_1, data_1 = agent1_client.emit("join-conversation",
                                           conversation,
                                           callback=True)
        self.assertTrue(ack_1)
        self.assertEqual(data_1, conv_no_loc)

        # Agent 2 has not joined yet; attempting to leave should be rejected.
        ack_leave_2, data_leave_2 = agent2_client.emit("leave-conversation",
                                                       conversation,
                                                       callback=True)
        self.assertFalse(ack_leave_2)
        self.assertEqual(data_leave_2, "not authorized for this conversation")

        # Separate agents are allowed to join the same conversation (WAI).
        ack_2, data_2 = agent2_client.emit("join-conversation",
                                           conversation,
                                           callback=True)
        self.assertTrue(ack_2)
        self.assertEqual(data_2, conv_no_loc)

        agent1_client.disconnect()
        agent2_client.disconnect()

    def test_redis_pubsub_handler(self):
        """Handles Redis Pub/Sub messages."""
        conversation1 = get_conversation_name("conversation_001")
        conversation2 = get_conversation_name("conversation_002")
        conversation1_without_location = (
            get_conversation_name_without_location("conversation_001"))

        dialogflow_event_sample1 = {
            "conversation": conversation1,
            "type": "CONVERSATION_STARTED",
        }
        redis_pubsub_pub_sample1 = {
            "conversation_name": conversation1_without_location,
            "data": json.dumps(dialogflow_event_sample1),
            "data_type": "conversation-lifecycle-event",
            "publish_time": "2021-12-09T20:05:37.275Z",
            "message_id": "3502221325816966",
        }
        redis_pubsub_sub_sample1 = {
            "type":
                "pmessage",
            "pattern":
                bytes(f"{self.server_id}*", encoding="raw_unicode_escape"),
            "channel":
                bytes(
                    f"{self.server_id}:{conversation1_without_location}",
                    encoding="raw_unicode_escape",
                ),
            "data":
                bytes(
                    json.dumps(redis_pubsub_pub_sample1),
                    encoding="raw_unicode_escape",
                ),
        }

        # Sets client1 and client2 to join different rooms
        client1 = socketio.test_client(app, auth={"token": self.valid_jwt})
        client2 = socketio.test_client(app, auth={"token": self.valid_jwt})
        client1.get_received()
        client2.get_received()
        client1.emit("join-conversation", conversation1)
        client2.emit("join-conversation", conversation2)
        client1.get_received()
        client2.get_received()
        # Publish to redis pubsub chanel for conversation1
        redis_pubsub_handler(redis_pubsub_sub_sample1)
        received = client1.get_received()
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["name"], "conversation-lifecycle-event")
        self.assertEqual(received[0]["args"][0], redis_pubsub_pub_sample1)
        received = client2.get_received()
        self.assertEqual(len(received), 0)


class TestRestAPI(unittest.TestCase):
    """Unit tests for REST APIs."""

    @staticmethod
    def get_gzip_data(dict_data):
        return gzip.compress(json.dumps(dict_data).encode("utf-8"))

    @staticmethod
    def get_json_object(gzip_data):
        return json.loads(gzip.decompress(gzip_data).decode("utf-8"))

    class FakeGetConversationResponse:
        """Fake dialogflow response for GET conversations."""

        def __init__(self, conversation_profile_name, conversation_name,
                     header):
            self.raw = FakeRawHTTPResponse(
                TestRestAPI.get_gzip_data({
                    "name": conversation_name,
                    "lifecycleState": "COMPLETED",
                    "conversationProfile": conversation_profile_name,
                    "startTime": "2021-11-09T21:50:16.522090Z",
                    "endTime": "2021-11-10T21:51:02.317614Z",
                    "conversationStage": "HUMAN_ASSIST_STAGE",
                }))
            self.status_code = 200
            self.headers = header

    class FakeCreateConversationResponse:
        """Fake dialogflow response for POST conversations."""

        def __init__(self, conversation_profile_name, conversation_name,
                     header):
            self.raw = FakeRawHTTPResponse(
                TestRestAPI.get_gzip_data({
                    "name": conversation_name,
                    "lifecycleState": "IN_PROGRESS",
                    "conversationProfile": conversation_profile_name,
                    "startTime": "2021-12-09T20:05:36.638749Z",
                    "conversationStage": "HUMAN_ASSIST_STAGE",
                }))
            self.status_code = 200
            self.headers = header

    class FakeListAnswerRecordResponse:
        """Fake dialogflow response for GET answerRecords."""

        def __init__(self, answer_record, header):
            self.raw = FakeRawHTTPResponse(
                TestRestAPI.get_gzip_data({
                    "answerRecords": [
                        answer_record,
                        {
                            "name": ("projects/"
                                     f"{_PROJECT_ID}/locations/{_LOCATION}/"
                                     "answerRecords/fake_answerrecord_002")
                        },
                    ],
                    "nextPageToken": "fake_next_page_token",
                }))
            self.status_code = 200
            self.headers = header

    class FakeUpdateAnswerRecordResponse:
        """Fake dialogflow response for PATCH answerRecords."""

        def __init__(self, answer_record):
            self.raw = FakeRawHTTPResponse(
                TestRestAPI.get_gzip_data(answer_record))
            self.status_code = 200
            self.headers = {
                "Content-Type": "application/json; charset=UTF-8",
                "Vary": "Origin, X-Origin, Referer",
                "Content-Encoding": "gzip",
                "Date": "Fri, 10 Dec 2021 18:40:17 GMT",
                "Server": "ESF",
                "Cache-Control": "private",
                "X-XSS-Protection": "0",
                "X-Frame-Options": "SAMEORIGIN",
                "X-Content-Type-Options": "nosniff",
                "Alt-Svc":
                    ('h3=":443"; ma=2592000,h3-29=":443"; ma=2592000,'
                     'h3-Q050=":443"; ma=2592000,h3-Q046=":443"; ma=2592000,'
                     'h3-Q043=":443"; ma=2592000,quic=":443"; ma=2592000; '
                     'v="46,43"'),
                "Transfer-Encoding": "chunked",
            }

    class FakeCompleteConversationResponse:
        """Fake dialogflow response for POST complete conversation."""

        def __init__(self, conversation_profile_name, conversation_name,
                     header):
            self.raw = FakeRawHTTPResponse(
                TestRestAPI.get_gzip_data({
                    "name": conversation_name,
                    "lifecycleState": "COMPLETED",
                    "conversationProfile": conversation_profile_name,
                    "startTime": "2021-12-10T20:46:29.127983Z",
                    "endTime": "2021-12-10T20:46:29.715573Z",
                    "conversationStage": "HUMAN_ASSIST_STAGE",
                }))
            self.status_code = 200
            self.headers = header

    def setUp(self):
        self.valid_jwt = main.generate_jwt()
        self.answer_record = {
            "name": ("projects/"
                     f"{_PROJECT_ID}/locations/{_LOCATION}/"
                     "answerRecords/fake_answerrecord_001"),
            "answerFeedback": {
                "correctnessLevel": "PARTIALLY_CORRECT",
                "clicked": True,
                "displayed": True,
                "clickTime": "2021-12-09T20:13:36.638749Z",
                "displayTime": "2021-12-09T20:07:36.638749Z",
            },
        }
        self.header = {
            "Content-Type": "application/json; charset=UTF-8",
            "Vary": "Origin, X-Origin, Referer",
            "Content-Encoding": "gzip",
            "Date": "Thu, 09 Dec 2021 20:05:37 GMT",
            "Server": "ESF",
            "Cache-Control": "private",
            "X-XSS-Protection": "0",
            "X-Frame-Options": "SAMEORIGIN",
            "X-Content-Type-Options": "nosniff",
            "Transfer-Encoding": "chunked",
        }
        self.conversation_profile_id = "fake_conversation_profile_id"
        self.conversation_id = "fake_conversation_id"
        self.conversation_profile_name = get_conversation_profile_name(
            self.conversation_profile_id)
        self.conversation_name = get_conversation_name(self.conversation_id)

    def tearDown(self):
        pass

    @patch("google.oauth2.id_token.verify_oauth2_token")
    @patch("jwt.decode")
    def test_check_jwt_valid_oidc(self, mock_jwt_decode, mock_verify):
        mock_jwt_decode.return_value = {"aud": "fake_audience"}
        mock_verify.return_value = {
            "iss": "https://accounts.google.com",
            "email": f"fake-sa@{auth.config.GCP_PROJECT_ID}.iam.gserviceaccount.com",
        }
        is_valid, msg = auth.check_jwt("Bearer fake_oidc_token")
        self.assertTrue(is_valid)
        self.assertEqual(msg, "Your Google ID token is valid.")

    @patch("google.oauth2.id_token.verify_oauth2_token")
    @patch("jwt.decode")
    def test_check_jwt_oidc_unauthorized_email(self, mock_jwt_decode, mock_verify):
        mock_jwt_decode.return_value = {"aud": "fake_audience"}
        mock_verify.return_value = {
            "iss": "https://accounts.google.com",
            "email": "unauthorized-sa@other-project.iam.gserviceaccount.com",
        }
        is_valid, _ = auth.check_jwt("Bearer fake_oidc_token")
        self.assertFalse(is_valid)

    @patch("google.oauth2.id_token.verify_oauth2_token")
    @patch("jwt.decode")
    def test_check_jwt_oidc_wrong_issuer(self, mock_jwt_decode, mock_verify):
        mock_jwt_decode.return_value = {"aud": "fake_audience"}
        mock_verify.return_value = {
            "iss": "https://untrusted-issuer.com",
            "email": f"fake-sa@{auth.config.GCP_PROJECT_ID}.iam.gserviceaccount.com",
        }
        is_valid, _ = auth.check_jwt("Bearer fake_oidc_token")
        self.assertFalse(is_valid)

    @patch("google.oauth2.id_token.verify_oauth2_token")
    def test_auth_options_check_google_oidc_token_success(self, mock_verify):
        import auth_options
        mock_verify.return_value = {
            "iss": "https://accounts.google.com",
            "email": f"fake-sa@{auth_options.config.GCP_PROJECT_ID}.iam.gserviceaccount.com",
        }
        is_valid, msg = auth_options.check_google_oidc_token("Bearer fake_oidc_token")
        self.assertTrue(is_valid)
        self.assertEqual(msg, "Your Google ID token is valid.")

    def test_register_jwt_auth_unset(self):
        client = app.test_client()
        response = client.post("/register",
                               headers={"Authorization": "fake-auth"})
        self.assertEqual(
            response.status_code,
            401,
            "Please customize authentication rules before deploying your"
            " service.",
        )

    def test_dialogflow_get_conversation(self):
        """Gets information about a conversation with valid JWT."""
        client = app.test_client()
        get_conversation_response = self.FakeGetConversationResponse(
            self.conversation_profile_name, self.conversation_name, self.header)
        with patch(
                "dialogflow.get_dialogflow",
                return_value=(get_conversation_response),
        ):
            response = client.get(
                "/v2beta1/projects/"
                f"{_PROJECT_ID}/locations/{_LOCATION}/"
                f"conversations/{self.conversation_id}",
                headers={"Authorization": self.valid_jwt},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"],
                         "application/json; charset=UTF-8")
        json_data = self.get_json_object(response.data)
        self.assertEqual(self.conversation_name, json_data["name"])

    def test_dialogflow_get_failure(self):
        """Tries to get information about a conversation without valid JWT."""
        client = app.test_client()
        get_conversation_response = self.FakeGetConversationResponse(
            self.conversation_profile_name, self.conversation_name, self.header)
        with patch(
                "dialogflow.get_dialogflow",
                return_value=(get_conversation_response),
        ):
            response = client.get("/v2beta1/projects/"
                                  f"{_PROJECT_ID}/locations/{_LOCATION}/"
                                  f"conversations/{self.conversation_id}")
        self.assertEqual(response.get_json(), {"message": "Token is missing."})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["Content-Type"], "application/json")

    def test_dialogflow_create_conversation(self):
        """Creates a conversation with valid JWT."""
        client = app.test_client()
        create_conversation_response = self.FakeCreateConversationResponse(
            self.conversation_profile_name, self.conversation_name, self.header)
        with patch(
                "dialogflow.post_dialogflow",
                return_value=(create_conversation_response),
        ):
            response = client.post(
                "/v2beta1/projects/"
                f"{_PROJECT_ID}/locations/{_LOCATION}/conversations",
                json={"conversation_profile": self.conversation_profile_name},
                headers={"Authorization": self.valid_jwt},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"],
                         "application/json; charset=UTF-8")
        json_data = self.get_json_object(response.data)
        self.assertIn("name", json_data)
        self.assertEqual(json_data["lifecycleState"], "IN_PROGRESS")
        self.assertEqual(json_data["conversationProfile"],
                         self.conversation_profile_name)
        self.assertIn("startTime", json_data)
        self.assertIn("conversationStage", json_data)

    def test_dialogflow_list_participants(self):
        """Lists participants with valid JWT."""
        client = app.test_client()
        list_participants_response = self.FakeListAnswerRecordResponse(
            self.answer_record, self.header)
        with patch("dialogflow.get_dialogflow", return_value=list_participants_response):
            response = client.get(
                f"/v2beta1/projects/{_PROJECT_ID}/locations/{_LOCATION}/conversations/{self.conversation_id}/participants",
                headers={"Authorization": self.valid_jwt},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["Content-Type"], "application/json; charset=UTF-8")

    def test_dialogflow_update_answerrecord(self):
        """Updates an answer record with valid JWT."""
        client = app.test_client()
        update_answer_record_response = self.FakeUpdateAnswerRecordResponse(
            self.answer_record)
        with patch(
                "dialogflow.patch_dialogflow",
                return_value=(update_answer_record_response),
        ):
            response = client.patch(
                "/v2beta1/projects/"
                f"{_PROJECT_ID}/locations/{_LOCATION}/answerRecords/"
                "fake_answerrecord_001?updateMask=answerFeedback",
                json=self.answer_record,
                headers={"Authorization": self.valid_jwt},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"],
                         "application/json; charset=UTF-8")
        self.assertEqual(self.get_json_object(response.data),
                         self.answer_record)

    def test_dialogflow_complete_conversation(self):
        """Completes a conversation with valid JWT."""
        client = app.test_client()
        complete_conversation_response = self.FakeCompleteConversationResponse(
            self.conversation_profile_name, self.conversation_name, self.header)
        with patch(
                "dialogflow.post_dialogflow",
                return_value=(complete_conversation_response),
        ):
            response = client.post(
                "/v2beta1/projects/"
                f"{_PROJECT_ID}/locations/{_LOCATION}/"
                f"conversations/{self.conversation_id}:complete",
                headers={"Authorization": self.valid_jwt},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"],
                         "application/json; charset=UTF-8")
        json_data = self.get_json_object(response.data)
        self.assertEqual(json_data["name"], self.conversation_name)
        self.assertEqual(json_data["lifecycleState"], "COMPLETED")
        self.assertEqual(json_data["conversationProfile"],
                         self.conversation_profile_name)
        self.assertIn("startTime", json_data)
        self.assertIn("endTime", json_data)
        self.assertIn("conversationStage", json_data)

    def test_dialogflow_unavailable(self):
        """Tries to send unavailable Dialogflow requests."""
        client = app.test_client()
        response = client.delete(
            f"/v2beta1/projects/{_PROJECT_ID}/locations/{_LOCATION}/invalidPath"
        )
        self.assertEqual(response.status_code, 404)
        self.assertIn(b"Not Found", response.data)
        self.assertEqual(response.headers["Content-Type"],
                         "text/html; charset=utf-8")
        method_resp = client.delete(
            f"/v2beta1/projects/{_PROJECT_ID}/locations/{_LOCATION}/conversationProfiles/{self.conversation_profile_id}"
        )
        self.assertEqual(method_resp.status_code, 405)

    def test_socketio_join_leave_validation_and_multi_agent(self):
        """Rejects invalid conversation names and non-member leave while allowing multi-agent join."""
        c1 = socketio.test_client(app, auth={"token": self.valid_jwt})
        c2 = socketio.test_client(app, auth={"token": self.valid_jwt})
        ack_bad, msg_bad = c1.emit("join-conversation", "invalid/key:servers", callback=True)
        self.assertFalse(ack_bad)
        self.assertEqual(msg_bad, "invalid conversation name")

        conv = get_conversation_name("conv_shared_1")
        ack_1, _ = c1.emit("join-conversation", conv, callback=True)
        self.assertTrue(ack_1)
        ack_leave_2, msg_leave_2 = c2.emit("leave-conversation", conv, callback=True)
        self.assertFalse(ack_leave_2)
        self.assertEqual(msg_leave_2, "not authorized for this conversation")
        ack_2, _ = c2.emit("join-conversation", conv, callback=True)
        self.assertTrue(ack_2)
        c1.disconnect()
        c2.disconnect()

    @patch("main.redis_client.set", return_value=True)
    def test_set_conversation_name_success(self, mock_redis_set):
        """Sets conversationIntegrationKey mapping successfully."""
        client = app.test_client()
        response = client.post(
            "/conversation-name",
            json={
                "conversationIntegrationKey": "genesys-conv-123",
                "conversationName": self.conversation_name,
            },
            headers={"Authorization": self.valid_jwt},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(),
            {"genesys-conv-123": self.conversation_name},
        )
        mock_redis_set.assert_called_once()

    def test_set_conversation_name_bad_request(self):
        """Rejects set conversation name request when missing fields."""
        client = app.test_client()
        response = client.post(
            "/conversation-name",
            json={"conversationIntegrationKey": ""},
            headers={"Authorization": self.valid_jwt},
        )
        self.assertEqual(response.status_code, 400)

    @patch(
        "main.redis_client.get",
        return_value=
        b"projects/fake_project_id/locations/global/conversations/fake_conversation_id",
    )
    def test_get_conversation_name_success(self, mock_redis_get):
        """Gets conversationName by conversationIntegrationKey."""
        client = app.test_client()
        response = client.get(
            "/conversation-name?conversationIntegrationKey=genesys-conv-123",
            headers={"Authorization": self.valid_jwt},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(),
            {"conversationName": self.conversation_name},
        )
        mock_redis_get.assert_called_once()

    def test_get_conversation_name_missing_param(self):
        """Rejects get conversation name when query param is missing."""
        client = app.test_client()
        response = client.get(
            "/conversation-name",
            headers={"Authorization": self.valid_jwt},
        )
        self.assertEqual(response.status_code, 400)

    @patch("main.redis_client.delete", return_value=1)
    def test_del_conversation_name_success(self, mock_redis_del):
        """Deletes conversationName by conversationIntegrationKey."""
        client = app.test_client()
        response = client.delete(
            "/conversation-name?conversationIntegrationKey=genesys-conv-123",
            headers={"Authorization": self.valid_jwt},
        )
        self.assertEqual(response.status_code, 200)
        mock_redis_del.assert_called_once()

    @patch("main.redis_client.delete", return_value=0)
    def test_del_conversation_name_not_found(self, unused_mock_redis_del):
        """Returns 404 when deleting a non-existent conversationIntegrationKey."""
        client = app.test_client()
        response = client.delete(
            "/conversation-name?conversationIntegrationKey=genesys-conv-123",
            headers={"Authorization": self.valid_jwt},
        )
        self.assertEqual(response.status_code, 404)

    def test_del_conversation_name_missing_param(self):
        """Rejects delete conversation name when query param is missing."""
        client = app.test_client()
        response = client.delete(
            "/conversation-name",
            headers={"Authorization": self.valid_jwt},
        )
        self.assertEqual(response.status_code, 400)

    @patch("main.redis_client.set", return_value=False)
    def test_set_conversation_name_redis_failure(self, unused_mock_redis_set):
        """Returns 400 if redis set operation fails."""
        client = app.test_client()
        response = client.post(
            "/conversation-name",
            json={
                "conversationIntegrationKey": "genesys-conv-123",
                "conversationName": self.conversation_name,
            },
            headers={"Authorization": self.valid_jwt},
        )
        self.assertEqual(response.status_code, 400)

    @patch("main.redis_client.get", return_value=None)
    def test_get_conversation_name_empty_redis(self, unused_mock_redis_get):
        """Returns empty string for conversationName when key does not exist in Redis."""
        client = app.test_client()
        response = client.get(
            "/conversation-name?conversationIntegrationKey=nonexistent-key",
            headers={"Authorization": self.valid_jwt},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"conversationName": ""})

    def test_check_jwt_malformed_token(self):
        """Fails gracefully when parsing completely malformed token."""
        is_valid, msg = auth.check_jwt("Bearer not.a.valid.jwt")
        self.assertFalse(is_valid)
        self.assertEqual(msg, "Failed to parse your token.")

    def test_check_jwt_bearer_with_whitespace(self):
        """Handles Bearer tokens with extra whitespace padding."""
        is_valid, msg = auth.check_jwt(f"Bearer    {self.valid_jwt}")
        self.assertTrue(is_valid)
        self.assertEqual(msg, "Your token is valid.")

    def test_check_jwt_valid_without_bearer_prefix(self):
        """Validates legitimate tokens passed without Bearer prefix."""
        is_valid, msg = auth.check_jwt(self.valid_jwt)
        self.assertTrue(is_valid)
        self.assertEqual(msg, "Your token is valid.")

    def test_check_jwt_malformed_without_bearer_prefix(self):
        """Fails gracefully when malformed token is passed without Bearer prefix."""
        is_valid, unused_msg = auth.check_jwt("malformed_raw_token")
        self.assertFalse(is_valid)

    def test_check_jwt_none_token(self):
        """Handles None token safely without raising AttributeError."""
        is_valid, msg = auth.check_jwt(None)
        self.assertFalse(is_valid)
        self.assertEqual(msg, "Failed to parse your token.")

    def test_check_jwt_empty_token(self):
        """Handles empty token string safely."""
        is_valid, msg = auth.check_jwt("")
        self.assertFalse(is_valid)
        self.assertEqual(msg, "Failed to parse your token.")

    @patch.object(auth, "jwt_secret_key", "")
    @patch(
        "auth.load_jwt_secret_key",
        side_effect=ValueError("Server JWT secret key is not configured."),
    )
    def test_check_jwt_empty_secret_fails(self, unused_mock_load):
        """Rejects JWT validation when server secret is empty."""
        is_valid, msg = auth.check_jwt(self.valid_jwt)
        self.assertFalse(is_valid)
        self.assertEqual(msg, "Server JWT secret key is not configured.")

    @patch.object(auth, "jwt_secret_key", "")
    @patch(
        "auth.load_jwt_secret_key",
        side_effect=ValueError("Server JWT secret key is not configured."),
    )
    def test_generate_jwt_empty_secret_raises(self, unused_mock_load):
        """Raises ValueError when generating JWT with empty secret."""
        with self.assertRaises(ValueError) as ctx:
            auth.generate_jwt()
        self.assertIn("Server JWT secret key is not configured",
                      str(ctx.exception))

    def test_load_jwt_secret_key_raises_when_unconfigured(self):
        """Raises ValueError when secret key cannot be loaded from file or env."""
        with patch.object(auth, "jwt_secret_key", ""):
            with patch("os.path.exists", return_value=False):
                with patch.dict(os.environ, {}, clear=True):
                    with self.assertRaises(ValueError) as ctx:
                        auth.load_jwt_secret_key()
                    self.assertIn("Server JWT secret key is not configured",
                                  str(ctx.exception))

    def test_forged_jwt_fails_verification(self):
        """Rejects forged tokens signed with wrong secret."""
        forged_secret = secrets.token_urlsafe(24)
        forged = jwt.encode(
            {
                "exp": datetime.now(timezone.utc) + timedelta(minutes=60),
                "gcp_agent_assist_project": _PROJECT_ID,
                "gcp_agent_assist_user": "attacker",
            },
            forged_secret,
            algorithm="HS256",
        )
        is_valid, msg = auth.check_jwt(forged)
        self.assertFalse(is_valid)
        self.assertEqual(msg, "Failed to parse your token.")

    def test_empty_key_signed_jwt_rejected(self):
        """Rejects forged token signed with empty HMAC secret."""
        header = base64.urlsafe_b64encode(
            json.dumps({
                "alg": "HS256",
                "typ": "JWT"
            }).encode("utf-8")).rstrip(b"=").decode("utf-8")
        payload = base64.urlsafe_b64encode(
            json.dumps({
                "exp": 2534023000,
                "gcp_agent_assist_project": _PROJECT_ID,
            }).encode("utf-8")).rstrip(b"=").decode("utf-8")
        msg = f"{header}.{payload}".encode("utf-8")
        sig = base64.urlsafe_b64encode(
            hmac.new(b"", msg,
                     hashlib.sha256).digest()).rstrip(b"=").decode("utf-8")
        raw_token = f"{header}.{payload}.{sig}"
        is_valid, msg = auth.check_jwt(raw_token)
        self.assertFalse(is_valid)
        self.assertEqual(msg, "Failed to parse your token.")

    def test_load_jwt_secret_key_empty_file_falls_back(self):
        """Falls back safely if secret key file exists but contains only whitespace or is empty."""
        fallback_secret = secrets.token_urlsafe(24)
        with patch.object(auth, "jwt_secret_key", ""):
            with patch("os.path.exists", return_value=True):
                with patch("builtins.open",
                           unittest.mock.mock_open(read_data="   \n")):
                    with patch.dict(
                            os.environ,
                        {"JWT_SECRET_KEY": fallback_secret},
                    ):
                        key = auth.load_jwt_secret_key()
                        self.assertEqual(key, fallback_secret)

    def test_dialogflow_invalid_location(self):
        """Rejects locations that would change the Dialogflow host."""
        client = app.test_client()
        with patch("dialogflow.get_dialogflow") as mock_get_dialogflow:
            for location in ("evil.example%23", "evil.example%3f", "a@b"):
                response = client.get(
                    f"/v2beta1/projects/{_PROJECT_ID}/locations/{location}/"
                    f"conversations/{self.conversation_id}",
                    headers={"Authorization": self.valid_jwt},
                )
                self.assertEqual(response.status_code, 400, location)
        mock_get_dialogflow.assert_not_called()

    def test_dialogflow_invalid_path(self):
        """Rejects a path that would retarget the proxied request."""
        client = app.test_client()
        with patch("dialogflow.get_dialogflow") as mock_get_dialogflow:
            response = client.get(
                f"/v2beta1/projects/{_PROJECT_ID}/locations/{_LOCATION}/"
                "conversations/%2e%2e/%2e%2e/agent",
                headers={"Authorization": self.valid_jwt},
            )
        self.assertEqual(response.status_code, 400)
        mock_get_dialogflow.assert_not_called()

    def test_resource_path_regex(self):
        valid = ("/v2beta1/projects/example.com:p1/locations/global/"
                 "conversations/c1/participants/p1:analyzeContent")
        self.assertIsNotNone(main.RESOURCE_PATH_REGEX.fullmatch(valid))
        for path in ("/v2/..", "/v2/../x", "/v2/./x", "/v2//x", "/v2/x/",
                     "/v2/x#y", "/v2/x?y", "/v2/x%2e", "/v2/x\\y"):
            self.assertIsNone(main.RESOURCE_PATH_REGEX.fullmatch(path), path)

    @patch("auth_options.requests.get")
    def test_check_genesyscloud_token_org_validation(self, mock_get):
        """Validates Genesys Cloud token against configured organization ID."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "id": "user-123",
            "organization": {
                "id": "org-legit-111"
            },
        }
        mock_get.return_value = mock_resp

        # Unconfigured GENESYS_CLOUD_ORGANIZATION_ID warns and allows (backward-compatible)
        with patch.object(main.config, "GENESYS_CLOUD_ORGANIZATION_ID", ""):
            with self.assertLogs(level="WARNING") as captured:
                self.assertTrue(
                    auth.auth_options.check_genesyscloud_token("fake-token"))
            self.assertTrue(
                any("GENESYS_CLOUD_ORGANIZATION_ID is not configured" in msg
                    for msg in captured.output))

        # Matching organization succeeds
        with patch.object(main.config, "GENESYS_CLOUD_ORGANIZATION_ID",
                          "org-legit-111"):
            self.assertTrue(
                auth.auth_options.check_genesyscloud_token("fake-token"))

        # Foreign organization fails closed when GENESYS_CLOUD_ORGANIZATION_ID is set
        with patch.object(main.config, "GENESYS_CLOUD_ORGANIZATION_ID",
                          "org-other-999"):
            self.assertFalse(
                auth.auth_options.check_genesyscloud_token("fake-token"))

        # Verify TLS and timeout flags are explicitly enforced
        _, kwargs = mock_get.call_args
        self.assertTrue(kwargs.get("verify"))
        self.assertEqual(kwargs.get("timeout"), 10)

        # Invalid region fails closed without making an outbound request
        mock_get.reset_mock()
        with patch.object(main.config, "GENESYS_CLOUD_REGION",
                          "evil.example/path"):
            self.assertFalse(
                auth.auth_options.check_genesyscloud_token("fake-token"))
        mock_get.assert_not_called()

    @patch("auth.requests.get")
    def test_check_app_auth_twilio(self, mock_get):
        """Validates Twilio app auth fails closed on bad config/inputs and enforces HTTPS."""
        runtime_sid = f"AC{secrets.token_hex(16)}"
        runtime_secret = secrets.token_hex(16)
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"sid": runtime_sid}
        mock_get.return_value = mock_resp

        with patch.object(main.config, "APP_AUTH_OPTION", "Twilio"):
            # Unconfigured TWILIO_ACCOUNT_SID fails closed
            with patch.object(main.config, "TWILIO_ACCOUNT_SID", ""):
                self.assertFalse(
                    auth.check_app_auth({
                        "accountSid": runtime_sid,
                        "authToken": runtime_secret,
                    }))
            mock_get.assert_not_called()

            # Invalid SID format fails closed
            with patch.object(main.config, "TWILIO_ACCOUNT_SID", "../evil"):
                self.assertFalse(
                    auth.check_app_auth({
                        "accountSid": runtime_sid,
                        "authToken": runtime_secret,
                    }))
            mock_get.assert_not_called()

            # Missing runtime credentials fail closed
            with patch.object(main.config, "TWILIO_ACCOUNT_SID", runtime_sid):
                self.assertFalse(auth.check_app_auth({"accountSid": runtime_sid}))
                self.assertFalse(auth.check_app_auth({"authToken": runtime_secret}))
                mock_get.assert_not_called()

                # Valid runtime credentials succeed with explicit verify=True and timeout=10
                self.assertTrue(
                    auth.check_app_auth({
                        "accountSid": runtime_sid,
                        "authToken": runtime_secret,
                    }))
                mock_get.assert_called_once()
                url = mock_get.call_args.args[0]
                kwargs = mock_get.call_args.kwargs
                self.assertEqual(
                    url,
                    f"https://api.twilio.com/2010-04-01/Accounts/{runtime_sid}.json",
                )
                self.assertTrue(kwargs.get("verify"))
                self.assertEqual(kwargs.get("timeout"), 10)

    @patch("auth_options.requests.get")
    def test_check_salesforce_token_validation_and_tls(self, mock_get):
        """Validates Salesforce token checks require org ID, valid host, and TLS verify."""
        runtime_token = secrets.token_hex(16)
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "user_id": "sf-user-1",
            "organization_id": "00D000000000001",
        }
        mock_get.return_value = mock_resp

        # Unconfigured org ID fails closed
        with patch.object(main.config, "SALESFORCE_ORGANIZATION_ID", ""):
            self.assertFalse(
                auth.auth_options.check_salesforce_token(runtime_token))
        mock_get.assert_not_called()

        # Invalid domain fails closed
        with patch.object(main.config, "SALESFORCE_ORGANIZATION_ID",
                          "00D000000000001"), \
             patch.object(main.config, "SALESFORCE_DOMAIN",
                          "evil.example/userinfo"):
            self.assertFalse(
                auth.auth_options.check_salesforce_token(runtime_token))
        mock_get.assert_not_called()

        # Valid config succeeds with verify=True and timeout=10
        with patch.object(main.config, "SALESFORCE_ORGANIZATION_ID",
                          "00D000000000001"), \
             patch.object(main.config, "SALESFORCE_DOMAIN",
                          "login.salesforce.com"):
            self.assertTrue(
                auth.auth_options.check_salesforce_token(runtime_token))
        mock_get.assert_called_once_with(
            "https://login.salesforce.com/services/oauth2/userinfo",
            headers={"Authorization": f"Bearer {runtime_token}"},
            timeout=10,
            verify=True,
        )

    @patch("auth_options.requests.get")
    def test_check_salesforce_lwc_token_uses_bearer_header(self, mock_get):
        """Verifies Salesforce LWC auth sends token in Authorization header, not URL query."""
        runtime_token = secrets.token_hex(16)
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "user_id": "sf-user-2",
            "organization_id": "00D000000000002",
        }
        mock_get.return_value = mock_resp

        with patch.object(main.config, "SALESFORCE_ORGANIZATION_ID", ""):
            self.assertFalse(
                auth.auth_options.check_salesforce_lwc_token(
                    f"Bearer {runtime_token}"))
        mock_get.assert_not_called()

        with patch.object(main.config, "SALESFORCE_ORGANIZATION_ID",
                          "00D000000000002"), \
             patch.object(main.config, "SALESFORCE_DOMAIN",
                          "myorg.my.salesforce.com"):
            self.assertTrue(
                auth.auth_options.check_salesforce_lwc_token(
                    f"Bearer {runtime_token}"))
        mock_get.assert_called_once_with(
            "https://myorg.my.salesforce.com/services/oauth2/userinfo",
            headers={"Authorization": f"Bearer {runtime_token}"},
            timeout=10,
            verify=True,
        )

    @patch("auth_options.requests.post")
    def test_check_twilio_token_validation_and_tls(self, mock_post):
        """Validates Twilio Flex token check requires valid host and enforces TLS verify."""
        runtime_token = secrets.token_hex(16)
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_post.return_value = mock_resp

        with patch.object(main.config, "TWILIO_FLEX_ENVIRONMENT", ""):
            self.assertFalse(
                auth.auth_options.check_twilio_token(runtime_token))
        mock_post.assert_not_called()

        with patch.object(main.config, "TWILIO_FLEX_ENVIRONMENT",
                          "example-1234.twil.io"):
            self.assertTrue(
                auth.auth_options.check_twilio_token(runtime_token))
        mock_post.assert_called_once_with(
            "https://example-1234.twil.io/verify",
            json={"Token": runtime_token},
            timeout=10,
            verify=True,
        )

    def test_check_five9_token_fails_closed_when_unconfigured(self):
        """Validates Five9 trust token fails closed when unset and uses exact match."""
        runtime_token = secrets.token_hex(16)
        with patch.object(main.config, "FIVE9_TRUST_TOKEN", ""):
            self.assertFalse(
                auth.auth_options.check_five9_token(f"Bearer {runtime_token}"))

        with patch.object(main.config, "FIVE9_TRUST_TOKEN", runtime_token):
            self.assertTrue(
                auth.auth_options.check_five9_token(f"Bearer {runtime_token}"))
            self.assertFalse(
                auth.auth_options.check_five9_token(
                    f"Bearer {secrets.token_hex(16)}"))


class TestDialogflowModule(unittest.TestCase):
    """Unit tests for dialogflow.py helper functions and session handling."""

    def test_get_authed_session_raises_when_none(self):
        with patch.object(dialogflow, "AUTHED_SESSION", None):
            with self.assertRaises(RuntimeError) as ctx:
                dialogflow._get_authed_session()
            self.assertIn("No credentials available", str(ctx.exception))

    def test_get_authed_session_returns_session(self):
        mock_session = MagicMock()
        with patch.object(dialogflow, "AUTHED_SESSION", mock_session):
            self.assertEqual(dialogflow._get_authed_session(), mock_session)

    def test_get_target_url(self):
        self.assertEqual(dialogflow.get_target_url("global", "v2/path"),
                         "https://dialogflow.googleapis.com/v2/path")
        self.assertEqual(
            dialogflow.get_target_url("us-central1", "v2/path"),
            "https://us-central1-dialogflow.googleapis.com/v2/path")

    def test_get_target_url_host_overrides(self):
        env = {
            "DIALOGFLOW_GLOBAL_HOST":
                "custom-dialogflow.example.com",
            "DIALOGFLOW_REGIONAL_HOST_TEMPLATE":
                "custom-{location}-dialogflow.example.com",
        }
        with patch.dict(os.environ, env, clear=False):
            self.assertEqual(dialogflow.get_target_url("global", "v2/path"),
                             "https://custom-dialogflow.example.com/v2/path")
            self.assertEqual(
                dialogflow.get_target_url("us-central1", "v2/path"),
                "https://custom-us-central1-dialogflow.example.com/v2/path")
        empty_env = {
            "DIALOGFLOW_GLOBAL_HOST": "",
            "DIALOGFLOW_REGIONAL_HOST_TEMPLATE": "",
        }
        with patch.dict(os.environ, empty_env, clear=False):
            self.assertEqual(dialogflow.get_target_url("global", "v2/path"),
                             "https://dialogflow.googleapis.com/v2/path")

    def test_get_target_url_rejects_host_injection(self):
        for location in ("evil.example#", "evil.example/", "a@b", "", "US"):
            with self.assertRaises(ValueError, msg=location):
                dialogflow.get_target_url(location, "v2/path")


class TestHttpStreamingCompanion(unittest.TestCase):
    """Unit tests for SocketIO streaming RPC proxy handlers in main.py."""

    def test_location_regex(self):
        res = (
            "projects/p1/locations/us-central1/conversations/c1/participants/p1"
        )
        match = main.LOCATION_REGEX.search(res)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "us-central1")

        res_global = "projects/p1/conversations/c1/participants/p1"
        match_global = main.LOCATION_REGEX.search(res_global)
        self.assertIsNone(match_global)

        res_injected = "projects/p1/locations/evil.example#/conversations/c1"
        self.assertIsNone(main.LOCATION_REGEX.search(res_injected))

    @patch("main.socketio.emit")
    def test_handle_stream_request_missing_method(self, mock_emit):
        with app.test_request_context():
            main.request.sid = "test-sid"
            main.handle_stream_request({"streamId": "s-missing", "payload": {}})
            mock_emit.assert_called_with(
                "stream-error",
                {
                    "streamId": "s-missing",
                    "payload": {
                        "error": {
                            "message": ('Missing required "method" parameter in'
                                        " initial stream-request."),
                            "code": 13,
                        }
                    },
                },
                to="test-sid",
            )

    @patch("main.socketio.emit")
    def test_handle_stream_request_unknown_method(self, mock_emit):
        with app.test_request_context():
            main.request.sid = "test-sid"
            main.handle_stream_request({
                "streamId": "s-unknown",
                "method": "invalid_method"
            })
            mock_emit.assert_called_with(
                "stream-error",
                {
                    "streamId": "s-unknown",
                    "payload": {
                        "error": {
                            "message":
                                ("Unknown streaming method: invalid_method"),
                            "code": 13,
                        }
                    },
                },
                to="test-sid",
            )

    @patch("main.socketio.emit")
    def test_handle_stream_request_missing_location(self, mock_emit):
        with app.test_request_context():
            main.request.sid = "test-sid"
            main.handle_stream_request({
                "streamId": "s-no-loc",
                "method": "streaming_reactive_companion_suggestions",
                "payload": {
                    "participant": "invalid/resource/path"
                },
            })
            mock_emit.assert_called_with(
                "stream-error",
                {
                    "streamId": "s-no-loc",
                    "payload": {
                        "error": {
                            "message":
                                ("Could not extract location from participant: "
                                 '"invalid/resource/path".'),
                            "code": 13,
                        }
                    },
                },
                to="test-sid",
            )

    @patch("webchannel.WebChannelClient")
    def test_handle_stream_request_new_stream_success(self, mock_client_cls):
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        with app.test_request_context():
            main.request.sid = "test-sid-1"
            main.handle_stream_request({
                "streamId": "s-success",
                "method": "streaming_reactive_companion_suggestions",
                "payload": {
                    "participant":
                        ("projects/p1/locations/us-central1/conversations/c1/"
                         "participants/p1")
                },
            })
            mock_client.connect.assert_called_once()
            mock_client.send.assert_called_once()
            self.assertIn("s-success", main.ACTIVE_STREAMS)
            self.assertIn("s-success",
                          main.SOCKET_SESSION_IDS_TO_STREAMS["test-sid-1"])

    @patch("webchannel.WebChannelClient")
    def test_handle_stream_request_already_active_forwards_payload(
            self, mock_client_cls):
        mock_client = MagicMock()
        main.ACTIVE_STREAMS["s-active"] = mock_client
        with app.test_request_context():
            main.request.sid = "test-sid-1"
            main.handle_stream_request({
                "streamId": "s-active",
                "payload": {
                    "text": "hello"
                },
            })
            mock_client_cls.assert_not_called()
            mock_client.send.assert_called_once_with({"text": "hello"})

    def test_handle_end_stream_cleans_resources(self):
        mock_client = MagicMock()
        main.ACTIVE_STREAMS["test-s1"] = mock_client
        main.SOCKET_SESSION_IDS_TO_STREAMS.setdefault("test-sid",
                                                      set()).add("test-s1")

        with app.test_request_context():
            main.request.sid = "test-sid"
            main.handle_end_stream({"streamId": "test-s1"})

        mock_client.close.assert_called_once()
        self.assertNotIn("test-s1", main.ACTIVE_STREAMS)
        self.assertNotIn(
            "test-s1",
            main.SOCKET_SESSION_IDS_TO_STREAMS.get("test-sid", set()))

    def test_stream_on_close_cleans_resources(self):
        main.ACTIVE_STREAMS["test-s2"] = MagicMock()
        main.SOCKET_SESSION_IDS_TO_STREAMS.setdefault("test-sid-2",
                                                      set()).add("test-s2")
        main._cleanup_stream("test-sid-2", "test-s2")
        self.assertNotIn("test-s2", main.ACTIVE_STREAMS)
        self.assertNotIn(
            "test-s2",
            main.SOCKET_SESSION_IDS_TO_STREAMS.get("test-sid-2", set()),
        )

    def test_server_id_uses_csprng_hex_prefix(self):
        """Verifies SERVER_ID uses 16-char hex token from secrets.token_hex(8)."""
        self.assertRegex(main.SERVER_ID, r"^[0-9a-f]{16}-\d+")

    @patch("main.redis_client.set", return_value=True)
    def test_crlf_log_injection_neutralized(self, unused_mock_set):
        """Verifies CRLF sequences in untrusted inputs are escaped in logs."""
        http_client = app.test_client()
        token = main.generate_jwt()
        malicious_key = "key\r\nFAKE_LOG: injected"
        malicious_conv = "conv\r\nFAKE_LOG: injected2"
        with self.assertLogs(level="INFO") as captured:
            resp = http_client.post(
                "/conversation-name",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "conversationIntegrationKey": malicious_key,
                    "conversationName": malicious_conv,
                },
            )
            self.assertEqual(resp.status_code, 200)
        for line in captured.output:
            self.assertNotIn("\r", line)
            self.assertNotIn("\n", line)
            self.assertIn("\\r\\nFAKE_LOG:", line)

    def test_get_redis_tls_kwargs(self):
        """Verifies Redis TLS enforces TLS 1.2+ with CA verification."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".pem") as ca_file:
            ca_file.write(
                "-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----\n"
            )
            ca_file.flush()
            self.assertEqual(
                main.get_redis_tls_kwargs(ca_file.name, ""),
                {
                    "ssl": True,
                    "ssl_cert_reqs": "required",
                    "ssl_min_version": ssl.TLSVersion.TLSv1_2,
                    "ssl_ca_certs": ca_file.name,
                },
            )

        self.assertEqual(
            main.get_redis_tls_kwargs(
                "/nonexistent/redis_ca_cert.pem",
                ("-----BEGIN CERTIFICATE-----\\nFAKE\\n"
                 "-----END CERTIFICATE-----"),
            ),
            {
                "ssl":
                    True,
                "ssl_cert_reqs":
                    "required",
                "ssl_min_version":
                    ssl.TLSVersion.TLSv1_2,
                "ssl_ca_data":
                    ("-----BEGIN CERTIFICATE-----\nFAKE\n"
                     "-----END CERTIFICATE-----"),
            },
        )

        with self.assertRaises(ValueError):
            main.get_redis_tls_kwargs("/nonexistent/redis_ca_cert.pem", "")

    def test_get_redis_auth_kwargs(self):
        """Verifies Redis AUTH supports file or env password and fails closed."""
        self.assertEqual(
            main.get_redis_auth_kwargs(
                "/nonexistent/redis_password", "env-secret"),
            {"password": "env-secret"},
        )

        with tempfile.NamedTemporaryFile(mode="w") as auth_file:
            auth_file.write("file-secret\n")
            auth_file.flush()
            self.assertEqual(
                main.get_redis_auth_kwargs(auth_file.name, "env-secret"),
                {"password": "file-secret"},
            )

        with self.assertRaises(ValueError):
            main.get_redis_auth_kwargs("/nonexistent/redis_password", "")


if __name__ == "__main__":
    unittest.main()
