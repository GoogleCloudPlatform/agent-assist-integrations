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

"""Module for interacting with Agent Assist Backend using
dialogflow_v2beta1 API version
Reference: https://cloud.google.com/python/docs/reference/dialogflow/latest/google.cloud.dialogflow_v2beta1
"""
import logging
import os
import re
import ssl
import threading
import time

import google.auth
import redis
from google.api_core.client_options import ClientOptions
from google.api_core.exceptions import (
    Aborted,
    Cancelled,
    DeadlineExceeded,
    FailedPrecondition,
    InternalServerError,
    OutOfRange,
    ResourceExhausted,
    ServiceUnavailable,
)
from google.cloud import dialogflow_v2beta1 as dialogflow

from audio_stream import Stream
from audiohook_config import config

# Wait for 2 units of 0.5 second for the redis client to set conversation name
AWAIT_REDIS_COUNTER = 2
AWAIT_REDIS_SECOND_PER_COUNTER = 0.5
# While a stream is paused, re-check the terminate flag at this interval.
STREAMING_PAUSED_WAIT_SECONDS = 1.0
# Bounded exponential backoff between failed StreamingAnalyzeContent calls.
STREAMING_RETRY_INITIAL_BACKOFF_SECONDS = 1.0
STREAMING_RETRY_MAX_BACKOFF_SECONDS = 30.0
# Minimum stream lifetime before a transient gRPC error is eligible for an
# immediate zero-backoff restart; shorter failures back off to avoid retry storms.
MIN_IMMEDIATE_RESTART_DURATION_SECONDS = 2.0
LOCATION_ID_REGEX = r"^projects\/[^/]+\/locations\/([^/]+)"

def get_redis_tls_kwargs(
    ca_cert_path: str,
    ca_cert_pem: str,
) -> dict:
    """Returns TLS 1.2+ kwargs for redis.StrictRedis with Server CA check."""
    tls_kwargs = {
        "ssl": True,
        "ssl_cert_reqs": "required",
        "ssl_min_version": ssl.TLSVersion.TLSv1_2,
    }
    if ca_cert_path and os.path.isfile(ca_cert_path):
        tls_kwargs["ssl_ca_certs"] = ca_cert_path
    elif ca_cert_pem:
        tls_kwargs["ssl_ca_data"] = ca_cert_pem.replace("\\n", "\n")
    else:
        raise ValueError(
            "Memorystore Server CA certificate not found. Mount the CA PEM at "
            "REDIS_CA_CERT_PATH or set REDIS_CA_CERT_PEM.")
    return tls_kwargs


def get_redis_auth_kwargs(
    password_path: str,
    password: str,
) -> dict:
    """Returns AUTH kwargs for redis.StrictRedis from Secret Manager or env."""
    if password_path and os.path.isfile(password_path):
        with open(password_path, "r", encoding="utf-8") as auth_file:
            secret = auth_file.read().rstrip("\r\n")
        if secret:
            return {"password": secret}
    if password:
        return {"password": password}
    raise ValueError(
        "Redis AUTH password not found. Mount the password at "
        "REDIS_PASSWORD_PATH or set REDIS_PASSWORD.")
credentials, project = google.auth.default()
# Initialize redis client with retry strategy for connection resilience
redis_client = redis.StrictRedis(
    host=config.redis_host, port=config.redis_port,
    health_check_interval=10,
    socket_connect_timeout=15,
    socket_keepalive=True,
    retry=redis.retry.Retry(
        redis.backoff.ExponentialBackoff(cap=5, base=1),
        5,
        supported_errors=(
            redis.exceptions.ConnectionError,
            redis.exceptions.TimeoutError,
            redis.exceptions.ResponseError
        )
    ),
    **get_redis_tls_kwargs(
        config.redis_ca_cert_path,
        config.redis_ca_cert_pem,
    ),
    **get_redis_auth_kwargs(
        config.redis_password_path,
        config.redis_password,
    ),
)

try:
    location_id = re.match(
        LOCATION_ID_REGEX, config.conversation_profile_name)[1]
except Exception as e:
    raise ValueError(
        "Conversation profile name is not in correct format") from e


def determine_dialogflow_api_endpoint(location: str) -> str:
    """Get Dialogflow api endpoint
    Reference: https://cloud.google.com/dialogflow/es/docs/reference/rest/v2-overview#service-endpoint
    """
    dialogflow_endpoint = "dialogflow.googleapis.com"
    if location != 'global':
        dialogflow_endpoint = f"{location}-dialogflow.googleapis.com"
    logging.debug("Dialogflow api endpoint %s", dialogflow_endpoint)
    return dialogflow_endpoint


def create_conversation_name(conversation_id: str, location_id: str, project: str) -> str:
    """Set conversation name for the object
    """
    return f"projects/{project}/locations/{location_id}/conversations/{conversation_id}"


def store_conversation_mapping(integration_key: str, conversation_name: str):
    """Stores the conversationIntegrationKey:conversationName mapping via UI Connector."""
    if not integration_key or not conversation_name:
        logging.warning("Cannot store mapping with empty key or conversation name.")
        return
    import requests
    try:
        url = f"{config.ui_connector_endpoint}/conversation-name"
        payload = {
            "conversationIntegrationKey": integration_key,
            "conversationName": conversation_name
        }
        
        # Authenticate using a Google OIDC token (Cloud Run to Cloud Run)
        headers = {"Content-Type": "application/json"}
        try:
            import google.auth.transport.requests
            import google.oauth2.id_token
            req = google.auth.transport.requests.Request()
            token = google.oauth2.id_token.fetch_id_token(req, config.ui_connector_endpoint)
            headers["Authorization"] = f"Bearer {token}"
        except Exception as e:
            logging.warning("Failed to fetch Google ID token: %s", repr(e))
            
        response = requests.post(url, json=payload, headers=headers, timeout=5)
        response.raise_for_status()
        logging.info(
            "Stored mapping in UI connector: %s -> %s",
            repr(integration_key),
            repr(conversation_name),
        )
    except Exception as e:
        logging.error(
            "Failed to store conversation name mapping for %s via UI connector: %s",
            repr(conversation_name),
            repr(e),
        )


def find_participant_by_role(role: dialogflow.Participant.Role, participants_list: list[dialogflow.Participant]) -> dialogflow.Participant | None:

    for participant in participants_list:
        if participant.role == role:

            logging.debug("the active participant is %s:%s ",
                          repr(participant.role), repr(participant.name))
            return participant

    return None


class DialogflowAPI:
    """Class for interacting with the Dialogflow API
    """

    def __init__(self) -> None:

        self.api_endpoint = determine_dialogflow_api_endpoint(
            location_id)
        self.participants_client = dialogflow.ParticipantsClient(
            credentials=credentials,
            client_options=ClientOptions(
                api_endpoint=self.api_endpoint)
        )
        self.conversations_client = dialogflow.ConversationsClient(
            credentials=credentials,
            client_options=ClientOptions(
                api_endpoint=self.api_endpoint
            )
        )
        self.conversation_profiles_client = dialogflow.ConversationProfilesClient(
            credentials=credentials, client_options=ClientOptions(
                api_endpoint=self.api_endpoint))

    def get_conversation_profile(
            self,
            conversation_profile_name: str) -> dialogflow.ConversationProfile:
        """Load conversation profile
        """
        logging.debug("Getting conversation profile for %s ",
                      repr(conversation_profile_name))
        return self.conversation_profiles_client.get_conversation_profile(
            request=dialogflow.GetConversationProfileRequest(
                name=conversation_profile_name
            )
        )

    def create_conversation(
        self,
        conversation_profile_name: str,
        conversation_id: str,
        labels: dict | None = None,
    ) -> dialogflow.Conversation:
        """Create conversation using conversation_id, a dynamically resolved
        conversation profile resource name, and optional labels.
        """
        if hasattr(conversation_profile_name, "name"):
            conversation_profile_name = conversation_profile_name.name
        conversation = dialogflow.Conversation(
            conversation_profile=conversation_profile_name
        )
        # Guard for google-cloud-dialogflow==2.47.0 where Conversation proto omits labels
        if labels:
            try:
                conversation.labels = labels
            except (AttributeError, KeyError, TypeError, ValueError):
                logging.debug(
                    "Conversation proto has no 'labels' field; skipping labels %s",
                    repr(labels),
                )
        project_path = self.conversations_client.common_location_path(
            project, location_id
        )
        conversation_request = dialogflow.CreateConversationRequest(
            parent=project_path,
            conversation=conversation,
            conversation_id=conversation_id,
        )
        conversation = self.conversations_client.create_conversation(
            request=conversation_request
        )
        logging.info(
            "Created conversation %s (profile %s) with labels %s for project path %s",
            repr(conversation.name),
            repr(conversation_profile_name),
            repr(labels),
            repr(project_path),
        )
        return conversation

    def analyze_text_content(
        self,
        participant_name: str,
        text: str,
        language_code: str | None = None,
    ):
        """Injects a synthetic text turn (Message #0) into the conversation transcript
        via unary AnalyzeContent(text_input=...).
        """
        effective_lang = (
            language_code.strip()
            if isinstance(language_code, str) and language_code.strip()
            else (config.language_code or "").strip()
        )
        text_input = dialogflow.TextInput(
            text=text, language_code=effective_lang
        )
        request = dialogflow.AnalyzeContentRequest(
            participant=participant_name,
            text_input=text_input,
        )
        return self.participants_client.analyze_content(request=request)

    def ingest_context_references(
        self, conversation_name: str, context_references: dict
    ):
        """Ingest context references for a conversation via ConversationsClient."""
        try:
            request = dialogflow.IngestContextReferencesRequest(
                conversation=conversation_name,
                context_references=context_references,
            )
            return self.conversations_client.ingest_context_references(
                request=request
            )
        except Exception as e:
            logging.error("Failed to ingest context references: %s", repr(e))
            return None

    def get_conversation(
            self, conversation_name: str) -> dialogflow.Conversation:
        """Get conversation using the conversation_name from dialogflow
        """

        get_conversation_request = dialogflow.GetConversationRequest(
            name=conversation_name,
        )

        conversation = self.conversations_client.get_conversation(
            request=get_conversation_request)

        return conversation

    def list_participant(self,
                         conversation_name: str) -> list[dialogflow.Participant]:
        """List existing participant for Human agent and End user

        Args:
            conversation_name (str): conversation name

        Returns:
            _type_: _description_
        """
        participants_pagers = self.participants_client.list_participants(
            dialogflow.ListParticipantsRequest(parent=conversation_name))
        participant_list = list(participants_pagers.__iter__())
        logging.debug("participant list %s, type ", repr(participant_list))
        return participant_list

    def create_participant(
            self, conversation_name: str,
            role: str):
        """Create both the agent and customer participant for the conversation

        Args:
            conversation_id (str): conversation id from the websocket message parameters
        """
        participant = dialogflow.Participant()
        participant.role = role
        participant = self.participants_client.create_participant(
            parent=conversation_name, participant=participant)
        logging.debug("Creating new participant %s:%s",
                      repr(role),
                      repr(participant))

        return participant

    def maintained_streaming_analyze_content(
            self,
            audio_stream: Stream,
            participant: dialogflow.Participant,
            audio_config: dialogflow.InputAudioConfig):
        """While the stream is not closed or terminated, maintain a steady call to streaming
        analyze content API endpoint
        """
        if participant is None:
            logging.error(
                "Skipping streaming analyze content: participant is None"
            )
            return
        logging.debug("Call streaming analyze content %s, %s",
                      repr(audio_stream.closed), repr(audio_stream.is_final))
        backoff_seconds = STREAMING_RETRY_INITIAL_BACKOFF_SECONDS
        while not audio_stream.terminate:
            if audio_stream.closed:
                # The stream is paused: block until it is resumed or
                # terminated instead of busy-spinning, which would hold the
                # GIL and starve every other call served by this process.
                audio_stream.active.wait(timeout=STREAMING_PAUSED_WAIT_SECONDS)
                continue
            if (
                hasattr(audio_stream, "wait_for_audio")
                and not audio_stream.wait_for_audio(timeout=STREAMING_PAUSED_WAIT_SECONDS)
            ):
                continue
            try:
                succeeded = self.streaming_analyze_content(
                    audio_stream,
                    participant,
                    audio_config)
            except Exception:  # pylint: disable=broad-except
                # Any other error must not kill the streaming thread, which
                # would silently stop transcription for the rest of the call.
                logging.exception(
                    "Unexpected error calling streaming analyze content for %s",
                    repr(participant.role.name))
                succeeded = False
            if succeeded:
                backoff_seconds = STREAMING_RETRY_INITIAL_BACKOFF_SECONDS
                continue
            # Retry with a bounded exponential backoff. Waiting on the
            # stopped event lets the session end without delay.
            audio_stream.stopped.wait(timeout=backoff_seconds)
            backoff_seconds = min(backoff_seconds * 2,
                                  STREAMING_RETRY_MAX_BACKOFF_SECONDS)

    @staticmethod
    def _update_recognition_state(audio_stream: Stream, participant, recognition_result) -> None:
        """Updates monotonic speech_end_offset and is_final from a recognition_result."""
        offset = recognition_result.speech_end_offset
        offset_ms = int(offset.seconds * 1000 + offset.microseconds / 1000)
        audio_stream.is_final = bool(recognition_result.is_final)
        if offset_ms > audio_stream.speech_end_offset:
            audio_stream.speech_end_offset = offset_ms
        if recognition_result.is_final:
            logging.debug(
                "Final transcript for %s: %s, and is final offset",
                repr(participant.role.name),
                repr(recognition_result.transcript),
            )
            if offset_ms > audio_stream.is_final_offset:
                audio_stream.is_final_offset = offset_ms
        logging.debug(
            "Role %s: Interim response recognition result transcript: %s, time %s",
            repr(participant.role.name),
            repr(recognition_result.transcript),
            repr(recognition_result.speech_end_offset),
        )

    @staticmethod
    def _close_request_iterator(req_iter) -> None:
        """Closes a suspended request generator so its finally block runs immediately."""
        if req_iter is None or not hasattr(req_iter, "close"):
            return
        try:
            req_iter.close()
        except ValueError:
            # Generator is currently executing on gRPC's request thread;
            # gen_exited.wait() below will synchronize with its exit.
            logging.debug("Request generator still executing during teardown; waiting for exit")

    @classmethod
    def _teardown_stream_rpc(
        cls,
        audio_stream: Stream,
        stream_cancel: threading.Event,
        gen_started: threading.Event,
        gen_exited: threading.Event,
        responses,
        req_iter=None,
    ) -> None:
        """Cancels in-flight request generator and response iterator before restart."""
        stream_cancel.set()
        if hasattr(audio_stream, "wake"):
            audio_stream.wake()
        if responses is not None and hasattr(responses, "cancel"):
            try:
                responses.cancel()
            except Exception:  # pylint: disable=broad-except
                logging.debug("Ignoring error cancelling streaming response iterator")
        if gen_started.is_set() and not gen_exited.is_set():
            cls._close_request_iterator(req_iter)
            gen_exited.wait(timeout=0.5)

    def streaming_analyze_content(
            self,
            audio_stream: Stream,
            participant: dialogflow.Participant,
            audio_config: dialogflow.InputAudioConfig):
        """Call dialogflow backend StreamingAnalyzeContent endpoint,
        and send the audio binary stream from Audiohook.

        Returns:
            True if the stream ended normally and can be restarted right
            away, False if it failed and should be retried with backoff.
        """
        stream_cancel = threading.Event()
        gen_started = threading.Event()
        gen_exited = threading.Event()
        responses = None
        req_iter = None
        stream_start = time.monotonic()
        try:
            logging.debug("call streaming analyze content for %s", repr(participant))
            req_iter = self.generator_streaming_analyze_content_request(
                audio_config,
                participant,
                audio_stream,
                stream_cancel=stream_cancel,
                gen_started=gen_started,
                gen_exited=gen_exited,
            )
            responses = self.participants_client.streaming_analyze_content(
                requests=req_iter)

            for response in responses:
                logging.debug("%s", repr(response))
                if not response.recognition_result:
                    continue
                self._update_recognition_state(
                    audio_stream, participant, response.recognition_result
                )

        except OutOfRange as e:
            logging.warning(
                "The single audio stream exceeded maximum duration restrictions %s ", repr(e))
            # return to restart the stream.
            return True
        except (DeadlineExceeded, ServiceUnavailable, Aborted, Cancelled) as e:
            elapsed = time.monotonic() - stream_start
            logging.warning(
                "Transient gRPC error in StreamingAnalyzeContent after %.2fs (%s); restarting stream.",
                elapsed,
                repr(e))
            # Restart immediately if the stream ran normally; back off on rapid failures.
            return elapsed >= MIN_IMMEDIATE_RESTART_DURATION_SECONDS
        except InternalServerError as e:
            logging.warning(
                "Internal server error in StreamingAnalyzeContent (%s); retrying with backoff.",
                repr(e))
            return False
        except FailedPrecondition as e:
            # Do not close the stream here: a closed stream is only re-opened
            # by the next "resumed" message, which may never come. Let the
            # caller retry with backoff instead.
            logging.warning(
                "Failed the precondition check for StreamingAnalyzeContent %s ", repr(e))
            return False
        except ResourceExhausted as e:
            logging.warning(
                "Exceed quota for calling streaming analyze content %s ", repr(e))
            return False
        finally:
            self._teardown_stream_rpc(
                audio_stream, stream_cancel, gen_started, gen_exited, responses, req_iter=req_iter
            )
        return True

    def complete_conversation(self, conversation_name: str):
        """Send complete conversation request to Dialogflow
        """
        self.conversations_client.complete_conversation(
            name=conversation_name
        )
        logging.debug("Call complete conversation for %s", repr(conversation_name))

    def generator_streaming_analyze_content_request(
            self,
            audio_config: dialogflow.InputAudioConfig,
            participant: dialogflow.Participant,
            audio_stream: Stream,
            stream_cancel: threading.Event | None = None,
            gen_started: threading.Event | None = None,
            gen_exited: threading.Event | None = None):
        """Generates and return an iterator for StreamingAnalyzeContentRequest,
        The first request should only include the input_audio_config
        And the following request contains the audio chunks as input_audio.
        The last request does not have any input_audio or input_audio_config and indicates that
        the server side is half-closing the streaming
        """
        if gen_started is not None:
            gen_started.set()
        try:
            if stream_cancel is not None and stream_cancel.is_set():
                return
            # Sending audio_config for participant
            enable_debugging_info = config.log_level.upper() == "DEBUG"
            generator = (
                audio_stream.generator(cancel_event=stream_cancel)
                if stream_cancel is not None
                else audio_stream.generator()
            )
            yield dialogflow.StreamingAnalyzeContentRequest(
                participant=participant.name,
                audio_config=audio_config,
                enable_debugging_info=enable_debugging_info,
                output_multiple_utterances=True,
            )

            for content in generator:
                if stream_cancel is not None and stream_cancel.is_set():
                    break
                # next audio chunks to streaming_analyze_content
                yield dialogflow.StreamingAnalyzeContentRequest(
                    input_audio=content,
                    enable_debugging_info=enable_debugging_info,
                    output_multiple_utterances=True,
                )

            if stream_cancel is None or not stream_cancel.is_set():
                logging.info(
                    "Participant: %s, streaming analyze content request, end streaming yield an empty request ",
                    repr(participant.name))
                yield dialogflow.StreamingAnalyzeContentRequest(
                    enable_debugging_info=enable_debugging_info,
                )
            logging.debug(
                "Ending the current audio stream session, start new session")
        finally:
            if gen_exited is not None:
                gen_exited.set()


def await_redis(conversation_name: str) -> bool:
    """Check if the redis memory store connection has been established or not
    """
    conversation_name = determine_conversation_name_without_location(
        conversation_name)
    servers_key = f"{conversation_name}:servers"
    # give the user bit time to accept the call and wait for the Agent Assist Backend
    # to create the redis memory store
    counter = AWAIT_REDIS_COUNTER

    def _check_exists():
        try:
            return (redis_client.exists(servers_key) != 0 or
                    redis_client.exists(conversation_name) != 0)
        except (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError) as e:
            logging.warning("Redis connection error in await_redis: %s", repr(e))
            return False

    redis_exists = _check_exists()
    while not redis_exists and counter > 0:
        time.sleep(AWAIT_REDIS_SECOND_PER_COUNTER)
        redis_exists = _check_exists()
        counter = counter - 1
    logging.debug("return to send resume message redis client exist %s and final counter %s ",
                  repr(redis_exists), repr(counter))
    return redis_exists


def determine_conversation_name_without_location(conversation_name: str):
    """Returns a conversation name without its location id."""
    conversation_name_without_location = conversation_name
    if '/locations/' in conversation_name:
        name_array = conversation_name.split('/')
        conversation_name_without_location = '/'.join(
            name_array[i] for i in [0, 1, -2, -1])
    return conversation_name_without_location
