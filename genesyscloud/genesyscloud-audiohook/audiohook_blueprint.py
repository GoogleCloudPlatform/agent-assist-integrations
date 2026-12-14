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

""" Module for receiving audio streaming from Audiohook Monitor and
call Agent Assist backend
"""
import json
import logging
import re
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from threading import Event, Lock, Thread
from typing import Any, Callable, Optional, Tuple

import numpy as np
from flask import Blueprint, request
from flask_sock import Sock
from google.api_core.exceptions import FailedPrecondition, NotFound
from google.cloud import dialogflow_v2beta1 as dialogflow
from simple_websocket import ConnectionClosed, Server

from audio_stream import Stream
from audiohook import DEFAULT_CONVERSATION_ID, AudioHook
from audiohook_config import config, get_conversation_timezone, get_project_number
from auth import verify_signature
from dialogflow_api import (DialogflowAPI, await_redis, create_conversation_name,
                            store_conversation_mapping, find_participant_by_role, location_id, project)

audiohook_bp = Blueprint("audiohook", __name__)
sock = Sock(audiohook_bp)


logging.getLogger()
logging.basicConfig(
    format='%(levelname)-8s [%(filename)s:%(lineno)d in '
           'function %(funcName)s] %(message)s',
    datefmt='%Y-%m-%d:%H:%M:%S',
    level=config.log_level.upper()
)


@dataclass
class OpenConversationState:
    """ Memorize the state after open message that is not a connection prob
    """
    agent_thread: Thread
    user_thread: Thread
    conversation_name: str
    is_opened: bool
    conversation_completed: bool = field(default=False)
    completion_lock: Any = field(default_factory=Lock, repr=False, compare=False)


def _safe_ws_send(
    ws: Server,
    ws_lock: Optional[Lock],
    close_event: Optional[Event],
    message_factory: Callable[[], dict],
    close_after_send: bool = False,
) -> bool:
    """Serializes AudioHook sequence generation and ws.send() under ws_lock."""
    lock_ctx = ws_lock if ws_lock is not None else nullcontext()
    with lock_ctx:
        if close_event is not None and close_event.is_set():
            return False
        try:
            ws.send(json.dumps(message_factory()))
            return True
        except (ConnectionClosed, OSError) as exc:
            logging.debug("Skipping ws.send on closed websocket: %s", repr(exc))
            return False
        finally:
            if close_after_send and close_event is not None:
                close_event.set()


def complete_conversation_once(
    dialogflow_api: Optional[DialogflowAPI],
    open_conversation_state: Optional[OpenConversationState],
    fallback_conversation_name: Optional[str] = None,
) -> None:
    """Idempotently completes a Dialogflow conversation, skipping probes."""
    if dialogflow_api is None:
        return
    if open_conversation_state is not None:
        conv_name = open_conversation_state.conversation_name or ""
        if not conv_name or DEFAULT_CONVERSATION_ID in conv_name:
            return
        with open_conversation_state.completion_lock:
            if open_conversation_state.conversation_completed:
                return
            open_conversation_state.conversation_completed = True
    else:
        conv_name = fallback_conversation_name or ""
        if not conv_name or DEFAULT_CONVERSATION_ID in conv_name:
            return
    try:
        dialogflow_api.complete_conversation(conv_name)
    except (FailedPrecondition, NotFound) as exc:
        logging.debug(
            "Conversation %s already completed or missing: %s",
            repr(conv_name),
            repr(exc),
        )
    except Exception as exc:  # pylint: disable=broad-except
        logging.error("Error completing conversation %s: %s", repr(conv_name), repr(exc))


def resolve_queue_config(parameters: dict) -> dict:
    """Resolves queue configuration (lob + conversation_profile) from the AudioHook
    "open" parameters.
    Match order:
        1. parameters.queueId / customConfig.queueId / customConfig.lob
        2. Trailing 8 digits of participant.dnis, dnis, participant.ani, ani
        3. config.queue_config["default"] (falls back to CONVERSATION_PROFILE_NAME)
    """
    parameters = parameters or {}
    custom_cfg = parameters.get("customConfig", {}) or {}
    queue_id = str(
        parameters.get("queueId") or custom_cfg.get("queueId") or custom_cfg.get("lob") or ""
    ).strip()
    if queue_id and queue_id in config.queue_config:
        return config.queue_config[queue_id]
    participant = parameters.get("participant", {}) or {}
    for raw_num in (
        participant.get("dnis"),
        parameters.get("dnis"),
        participant.get("ani"),
        parameters.get("ani"),
    ):
        if not raw_num:
            continue
        digits = "".join(filter(str.isdigit, str(raw_num)))
        suffix_8 = digits[-8:] if len(digits) >= 8 else digits
        if suffix_8 and suffix_8 in config.queue_config:
            return config.queue_config[suffix_8]
    return config.queue_config.get("default") or {
        "lob": "default",
        "conversation_profile": config.conversation_profile_name,
    }


_DATE_FORMAT = "%Y/%m/%d"
_DEFAULT_LOB = "default"
_TIME_FORMAT = "%H:%M"
_MULTI_REGION_DATASTORE_LOCATIONS = ("global", "us", "eu")


def resolve_effective_language_code(conversation_profile) -> str:
    """Resolves the BCP-47 language code for context ingestion and text turns.

    Dialogflow validates ingestedContextReferences.languageCode against the
    ConversationProfile language (failing with INGESTION_STATUS_LANGUAGE_MISMATCH
    on e.g. 'ja' vs 'ja-JP') and ignores Chirp auto-detect 'auto'. Prefer the
    profile's language_code or stt_config.language_code before falling back to
    config.language_code.
    """
    profile_lang = getattr(conversation_profile, "language_code", None)
    if isinstance(profile_lang, str):
        cleaned = profile_lang.strip()
        if cleaned and cleaned.lower() != "auto":
            return cleaned
    stt_cfg = getattr(conversation_profile, "stt_config", None)
    stt_lang = getattr(stt_cfg, "language_code", None)
    if isinstance(stt_lang, str):
        cleaned = stt_lang.strip()
        if cleaned and cleaned.lower() != "auto":
            return cleaned
    return (config.language_code or "").strip()


def build_summarization_context_banner(lob: str) -> str:
    """Builds a localized date/time banner for summarization context (Message #0)."""
    now_local = datetime.now(get_conversation_timezone())
    call_date = now_local.strftime(_DATE_FORMAT)
    call_time = now_local.strftime(_TIME_FORMAT)
    yesterday = (now_local - timedelta(days=1)).strftime(_DATE_FORMAT)
    tomorrow = (now_local + timedelta(days=1)).strftime(_DATE_FORMAT)
    return (
        f"[CONTEXT FOR SUMMARIZATION ONLY: call_date={call_date}, "
        f"call_time={call_time}, yesterday={yesterday}, "
        f"tomorrow={tomorrow}, lob={lob.lower()}]"
    )


def _dedupe_project_datastore_uris(
    suffix: str, project_candidates: tuple[Optional[str], ...]
) -> list[str]:
    """Builds deduplicated data store URIs for each non-empty project identifier."""
    uris: list[str] = []
    for proj_val in project_candidates:
        cleaned = str(proj_val).strip() if proj_val else ""
        if not cleaned:
            continue
        uri = f"projects/{cleaned}{suffix}"
        if uri not in uris:
            uris.append(uri)
    return uris


def _resolve_full_datastore_uris(
    raw_ds: str, proj_num: Optional[str], eff_proj: str
) -> list[str]:
    """Resolves a full projects/.../dataStores/... URI, preserving cross-project paths."""
    match = re.fullmatch(r"projects/([^/\s]+)(/locations/.+)", raw_ds)
    if not match:
        return [raw_ds]
    orig_proj, suffix = match.group(1), match.group(2)
    local_projects = {p for p in (eff_proj, proj_num) if p}
    if orig_proj not in local_projects:
        return [raw_ds]
    return _dedupe_project_datastore_uris(suffix, (proj_num, orig_proj, eff_proj))


def _resolve_datastore_location() -> str:
    """Returns explicit DATASTORE_LOCATION, multi-region location_id, or 'global'."""
    if config.datastore_location and str(config.datastore_location).strip():
        return str(config.datastore_location).strip()
    if location_id in _MULTI_REGION_DATASTORE_LOCATIONS:
        return location_id
    return "global"


def build_datastore_names() -> list[str]:
    """Returns deduplicated Vertex AI Search data store resource names for PGKA.

    Dialogflow CX Data Store tools bind data stores using numeric project
    numbers in multi-region locations ('global', 'us', 'eu'). Emitting both
    numeric project_number (when known) and project_id paths ensures exact
    string-key matching in SearchConfig filterSpecs. Cross-project full
    resource paths are returned untouched.
    """
    raw_ds = str(config.datastore_id).strip() if config.datastore_id else ""
    if not raw_ds:
        return []
    proj_num = get_project_number()
    eff_proj = (config.project_id or "").strip() or (project or "").strip()
    if raw_ds.startswith("projects/"):
        return _resolve_full_datastore_uris(raw_ds, proj_num, eff_proj)
    suffix = (
        f"/locations/{_resolve_datastore_location()}"
        f"/collections/default_collection/dataStores/{raw_ds}"
    )
    return _dedupe_project_datastore_uris(suffix, (proj_num, eff_proj))


def build_datastore_name() -> str:
    """Returns the primary Vertex AI Search data store resource name for PGKA."""
    names = build_datastore_names()
    return names[0] if names else ""


def build_gka_search_context_references(
    lob: str,
    language_code: Optional[str] = None,
    datastore_names: Optional[list[str]] = None,
) -> tuple[Optional[str], dict]:
    """Builds the gka_search_config context reference for PGKA/GKA retrieval.

    Filters the shared data store by normalized LOB (omitted when lob is
    'default' to avoid empty results on unmapped/single-LOB queues) and
    optionally appends SearchConfig.boostSpecs from config.gka_boost_specs.
    Returns (lob_filter_or_none, context_references_dict).
    """
    resolved_datastores = (
        datastore_names if datastore_names is not None else build_datastore_names()
    )
    if not resolved_datastores:
        return None, {}

    normalized_lob = (lob or "").strip().lower()
    lob_filter: Optional[str] = None
    search_config: dict = {}

    if normalized_lob and normalized_lob != _DEFAULT_LOB:
        lob_filter = f'lob: ANY("{normalized_lob}")'
        search_config["filterSpecs"] = [
            {
                "dataStores": resolved_datastores,
                "filter": lob_filter,
            }
        ]

    if config.gka_boost_specs:
        search_config["boostSpecs"] = [
            {
                "dataStores": resolved_datastores,
                "spec": [
                    {
                        "conditionBoostSpecs": list(config.gka_boost_specs),
                    }
                ],
            }
        ]

    if not search_config:
        return None, {}

    effective_language_code = (
        language_code.strip()
        if isinstance(language_code, str) and language_code.strip()
        else (config.language_code or "").strip()
    )
    # ContextReference is nested under Conversation in dialogflow_v2beta1
    # (google-cloud-dialogflow>=2.41).
    context_reference_type = dialogflow.Conversation.ContextReference
    context_references = {
        "gka_search_config": context_reference_type(
            context_contents=[
                context_reference_type.ContextContent(
                    content=json.dumps(search_config, allow_nan=False),
                    content_format=context_reference_type.ContextContent.ContentFormat.JSON,
                )
            ],
            update_mode=context_reference_type.UpdateMode.OVERWRITE,
            language_code=effective_language_code,
        )
    }
    return lob_filter, context_references


def _maybe_ingest_gka_search_config(
    dialogflow_api: DialogflowAPI,
    conversation_name: str,
    lob: str,
    effective_language_code: str,
) -> None:
    """Ingests gka_search_config when DATASTORE_ID resolves valid URIs and specs."""
    if not config.datastore_id or not str(config.datastore_id).strip():
        return
    datastore_names = build_datastore_names()
    if not datastore_names:
        logging.warning(
            "Skipping gka_search_config ingestion for %s: no valid data store URIs resolved from DATASTORE_ID=%s",
            repr(conversation_name),
            repr(config.datastore_id),
        )
        return
    lob_filter, context_references = build_gka_search_context_references(
        lob,
        language_code=effective_language_code,
        datastore_names=datastore_names,
    )
    if not context_references:
        return
    res_ingest = dialogflow_api.ingest_context_references(
        conversation_name, context_references
    )
    if res_ingest is not None:
        logging.info(
            "Successfully ingested gka_search_config (filter=%s, boost_specs=%d, language=%s) for conversation %s",
            repr(lob_filter),
            len(config.gka_boost_specs),
            repr(effective_language_code),
            repr(conversation_name),
        )


def process_open_conversation_message(
        conversation_id: str,
        parameters: dict,
        dialogflow_api: DialogflowAPI,
        agent_stream: Stream,
        customer_stream: Stream,
        ws: Server,
        audiohook: AudioHook,
        ws_lock: Optional[Lock] = None,
        close_event: Optional[Event] = None,
        session_holder: Optional[dict] = None,
) -> OpenConversationState:
    """Process "open" message get from Audiohook Monitor, and establish a state
    object for conversation_name, agent_thread, user_thread, and is_opened bool
    """
    queue_config = resolve_queue_config(parameters)
    lob = str(queue_config.get("lob") or _DEFAULT_LOB)
    conversation_profile_name = (
        queue_config.get("conversation_profile") or config.conversation_profile_name
    )
    if f"/locations/{location_id}/" not in conversation_profile_name:
        logging.error(
            "Resolved profile %s is not in location '%s'; falling back to %s",
            repr(conversation_profile_name),
            repr(location_id),
            repr(config.conversation_profile_name),
        )
        conversation_profile_name = config.conversation_profile_name
    logging.info(
        "Resolved call session to LOB: '%s', Profile: '%s'",
        repr(lob),
        repr(conversation_profile_name),
    )

    conversation_profile = dialogflow_api.get_conversation_profile(
        conversation_profile_name=conversation_profile_name)
    effective_language_code = resolve_effective_language_code(conversation_profile)
    agent_audio_config = agent_stream.define_audio_config(conversation_profile)
    customer_audio_config = customer_stream.define_audio_config(
        conversation_profile)
    normalized_conversation_id = 'a' + conversation_id
    conversation_name = create_conversation_name(
        normalized_conversation_id, location_id, project)
    is_new_conversation = False
    try:
        dialogflow_api.get_conversation(
            conversation_name)
    except NotFound as e:
        is_new_conversation = True
        logging.warning("Error getting the conversation : %s", repr(e))
        dialogflow_api.create_conversation(
            conversation_profile_name,
            normalized_conversation_id,
            labels={"lob": lob.lower()},
        )
    if session_holder is not None:
        session_holder["conversation_name"] = conversation_name

    store_conversation_mapping(conversation_id, conversation_name)

    if is_new_conversation:
        _maybe_ingest_gka_search_config(
            dialogflow_api, conversation_name, lob, effective_language_code
        )

    participant_agent = None
    participant_user = None
    try:
        participants_list = dialogflow_api.list_participant(
            conversation_name)
        participant_agent = find_participant_by_role(
            dialogflow.Participant.Role.HUMAN_AGENT, participants_list)
        participant_user = find_participant_by_role(
            dialogflow.Participant.Role.END_USER, participants_list)
        if not participant_agent:
            participant_agent = dialogflow_api.create_participant(
                conversation_name=conversation_name, role="HUMAN_AGENT")
        if not participant_user:
            participant_user = dialogflow_api.create_participant(
                conversation_name=conversation_name, role="END_USER")
    except NotFound as e:
        logging.error("Participants not found %s: ", repr(e))

    if is_new_conversation and participant_agent:
        banner = build_summarization_context_banner(lob)
        try:
            dialogflow_api.analyze_text_content(
                participant_agent.name,
                banner,
                language_code=effective_language_code,
            )
            logging.info("Message #0 Context injected: %s", repr(banner))
        except Exception as e:
            logging.error("Error injecting Message #0 context turn: %s", repr(e))

    # Streaming threads are daemon threads so that they can never keep the
    # gunicorn worker process alive after its main loop has exited.
    agent_thread = Thread(
        target=dialogflow_api.maintained_streaming_analyze_content, args=(
            agent_stream, participant_agent, agent_audio_config), daemon=True)
    user_thread = Thread(
        target=dialogflow_api.maintained_streaming_analyze_content, args=(
            customer_stream, participant_user, customer_audio_config), daemon=True)
    _safe_ws_send(ws, ws_lock, close_event, audiohook.create_opened_message)
    return OpenConversationState(
        agent_thread,
        user_thread,
        conversation_name,
        True)


def start_streaming_threads(open_conversation_state: OpenConversationState):
    """Start the agent and customer streaming threads if not started yet.

    threading.Thread.start() raises RuntimeError when called more than once,
    so this is safe to call on every "resumed" message.
    """
    for thread in (open_conversation_state.agent_thread,
                   open_conversation_state.user_thread):
        if thread.ident is None:
            thread.start()


def process_ongoing_conversation_messages(
        message: json,
        dialogflow_api: DialogflowAPI,
        audiohook: AudioHook,
        agent_stream: Stream,
        customer_stream: Stream,
        open_conversation_state: OpenConversationState,
        ws: Server,
        ws_lock: Optional[Lock] = None,
        close_event: Optional[Event] = None) -> bool:
    """Process string messages that are not "open" and "ping" from Audiohook client through websocket.

    Note:
        Audiohook client passes Null UUIDs (00000000-0000-0000-0000-000000000000)
        as conversationId and participant.id parameters to identify connection probes.
        https://developer.genesys.cloud/devapps/audiohook/protocol-reference#openparameters

    Reference: https://developer.genesys.cloud/devapps/audiohook/protocol-reference

    Return:
        True, if there is a connection close message. So the outer loop for
        receiving audio can be completed
        False, for other messages to continue process messages from websocket
    """
    message_type = message.get("type")
    match message_type:
        case "resumed":
            # The first paused message after open message sets the
            # closed to True, now after resume, need to flip the bit.
            # Audiohook can send "paused"/"resumed" several times in the same
            # session (startPaused, hold, secure pause), so the streaming
            # threads are only started on the first "resumed". Later
            # "resumed" messages only re-open the streams.
            customer_stream.resume()
            agent_stream.resume()
            start_streaming_threads(open_conversation_state)
        case "paused":
            customer_stream.pause()
            agent_stream.pause()
            logging.debug("Audio stream is paused")
        case "close":
            # This "close" is for ending a real conversation
            agent_stream.stop()
            customer_stream.stop()
            _safe_ws_send(
                ws,
                ws_lock,
                close_event,
                audiohook.create_close_message,
                close_after_send=True,
            )
            complete_conversation_once(dialogflow_api, open_conversation_state)
            # wait for the two thread to finish then terminate
            logging.debug("Stop streaming threads for customers and agents")
            return True
        case "discarded":
            raw_params = message.get("parameters")
            params = raw_params if isinstance(raw_params, dict) else {}
            start_time = params.get("start") or message.get("START_TIME")
            duration = params.get("discarded") or message.get("DURATION")
            logging.info(
                "Currently the audio stream has been paused from %s for about %s",
                repr(start_time),
                repr(duration))
    return False


def wait_for_redis_resume(open_conversation_state: OpenConversationState,
                          audiohook: AudioHook, ws: Server,
                          ws_lock: Optional[Lock] = None,
                          close_event: Optional[Event] = None):
    await_redis(
            open_conversation_state.conversation_name)
    # Always send the resume after awaiting the redis, don't stop the audio streaming
    # even if redis client is not set, unless the websocket has already closed.
    _safe_ws_send(ws, ws_lock, close_event, audiohook.create_resume_message)


@sock.route('/connect')
def audiohook_connect(ws: Server):
    """Genesys Cloud Audiohook connector

    Args:
        ws (Server): Websocket server for exchange messages
    """
    if not config.api_key and not config.client_secret:
        logging.warning(
            "Rejecting AudioHook connection: neither API_KEY nor CLIENT_SECRET is configured"
        )
        try:
            ws.close(
                reason=1008,
                message="Policy Violation: AudioHook authentication is not configured",
            )
        except Exception:  # pylint: disable=broad-except
            ws.close()
        return

    # Extract raw unparsed request URI to match what Genesys dialed exactly (path + query params)
    raw_uri = request.environ.get('RAW_URI') or request.environ.get('REQUEST_URI')
    if raw_uri:
        request_target = raw_uri
    elif request.query_string:
        request_target = f"{request.path}?{request.query_string.decode('utf-8')}"
    else:
        request_target = request.path

    # Verify RFC 9421 signature & API key from WebSocket handshake headers
    # Note: flask_sock completes the HTTP upgrade handshake before entering this route.
    # Therefore, rejecting unauthorized connections with RFC 6455 close status code
    # 1008 (Policy Violation) is the standard protocol-compliant approach.
    is_valid, err_msg = verify_signature(
        headers=dict(request.headers),
        method=request.method,
        path=request.path,
        request_target=request_target,
        client_secret=config.client_secret,
        expected_api_key=config.api_key,
    )
    if not is_valid:
        logging.warning("Unauthorized AudioHook connection rejected: %s",
                        repr(err_msg))
        try:
            ws.close(reason=1008, message=f"Policy Violation: {err_msg}")
        except Exception:  # pylint: disable=broad-except
            ws.close()
        return

    run_audiohook_connection(ws)


def run_audiohook_connection(ws: Server):
    """Run one Audiohook websocket connection and always clean it up.

    Args:
        ws (Server): Websocket server for exchange messages
    """
    agent_stream = Stream(
        config.rate, chunk_size=config.chunk_size)
    customer_stream = Stream(
        config.rate, chunk_size=config.chunk_size)
    ws_lock = Lock()
    close_event = Event()
    session_holder: dict = {}
    try:
        handle_audiohook_session(
            ws,
            agent_stream,
            customer_stream,
            ws_lock=ws_lock,
            close_event=close_event,
            session_holder=session_holder,
        )
    except ConnectionClosed:
        logging.info("Audiohook client closed the websocket connection")
    except Exception:  # pylint: disable=broad-except
        # Never let an exception escape a flask_sock route. flask_sock only
        # handles ConnectionClosed: any other exception skips ws.close(), and
        # gunicorn then writes an HTTP 500 onto the upgraded socket and keeps
        # it as a keep-alive HTTP connection while the websocket reader thread
        # still owns the same file descriptor. That race surfaces as
        # "OSError: [Errno 9] Bad file descriptor" and can take down the
        # gunicorn worker for every call on the instance.
        logging.exception(
            "Unexpected error in Audiohook session, closing the session")
    finally:
        # Always stop both streaming threads and complete any open conversation,
        # whatever ended the session (close message, abrupt disconnect, or error),
        # so neither threads nor Dialogflow conversations outlive the websocket.
        with ws_lock:
            close_event.set()
        agent_stream.stop()
        customer_stream.stop()
        complete_conversation_once(
            session_holder.get("dialogflow_api"),
            session_holder.get("open_conversation_state"),
            fallback_conversation_name=session_holder.get("conversation_name"),
        )


def _handle_open_message(
    conversation_id: str,
    parameters: dict,
    dialogflow_api: DialogflowAPI,
    agent_stream: Stream,
    customer_stream: Stream,
    open_conversation_state: Optional[OpenConversationState],
    ws: Server,
    audiohook: AudioHook,
    ws_lock: Optional[Lock] = None,
    close_event: Optional[Event] = None,
    session_holder: Optional[dict] = None,
) -> Optional[OpenConversationState]:
    """Handles an AudioHook 'open' control message."""
    if conversation_id == DEFAULT_CONVERSATION_ID:
        logging.debug("Connection Probe, not creating Dialogflow Conversation")
        _safe_ws_send(ws, ws_lock, close_event, audiohook.create_opened_message)
        return open_conversation_state
    if open_conversation_state is not None:
        return open_conversation_state

    open_conversation_state = process_open_conversation_message(
        conversation_id,
        parameters,
        dialogflow_api,
        agent_stream,
        customer_stream,
        ws,
        audiohook,
        ws_lock=ws_lock,
        close_event=close_event,
        session_holder=session_holder,
    )
    logging.debug("open conversation message %s ", repr(open_conversation_state))
    await_redis_thread = Thread(
        target=wait_for_redis_resume,
        args=(open_conversation_state, audiohook, ws, ws_lock, close_event),
        daemon=True,
    )
    await_redis_thread.start()
    return open_conversation_state


def _handle_text_message(
    data: str,
    dialogflow_api: DialogflowAPI,
    audiohook: AudioHook,
    agent_stream: Stream,
    customer_stream: Stream,
    open_conversation_state: Optional[OpenConversationState],
    ws: Server,
    ws_lock: Optional[Lock] = None,
    close_event: Optional[Event] = None,
    session_holder: Optional[dict] = None,
) -> Tuple[Optional[OpenConversationState], bool]:
    """Parses and dispatches a single JSON control message from AudioHook."""
    try:
        json_message = json.loads(data)
    except ValueError as e:
        logging.warning(
            "Not a valid JSON message %s, error details %s ",
            repr(data),
            repr(e),
        )
        return open_conversation_state, False

    message_type = json_message.get("type")
    logging.info("Handle %s message %s", repr(message_type), repr(json_message))
    parameters = json_message.get("parameters", {})
    conversation_id = parameters.get(
        "conversationId", DEFAULT_CONVERSATION_ID
    )
    audiohook.set_session_id(json_message.get("id", 0))
    audiohook.set_client_sequence(json_message.get("seq"))

    if message_type == "open":
        open_conversation_state = _handle_open_message(
            conversation_id,
            parameters,
            dialogflow_api,
            agent_stream,
            customer_stream,
            open_conversation_state,
            ws,
            audiohook,
            ws_lock=ws_lock,
            close_event=close_event,
            session_holder=session_holder,
        )
        return open_conversation_state, False
    if message_type == "ping":
        _safe_ws_send(ws, ws_lock, close_event, audiohook.create_pong_message)
        return open_conversation_state, False
    if message_type == "close" and open_conversation_state is None:
        _safe_ws_send(
            ws,
            ws_lock,
            close_event,
            audiohook.create_close_message,
            close_after_send=True,
        )
        return open_conversation_state, True
    if open_conversation_state is not None:
        should_close = process_ongoing_conversation_messages(
            json_message,
            dialogflow_api,
            audiohook,
            agent_stream,
            customer_stream,
            open_conversation_state,
            ws,
            ws_lock=ws_lock,
            close_event=close_event,
        )
        if should_close:
            logging.info("Disconnecting Audiohook with the server")
            return open_conversation_state, True
    return open_conversation_state, False


def _handle_audio_frame(
    data: Optional[bytes], customer_stream: Stream, agent_stream: Stream
):
    """Splits interleaved 2-channel 8-bit PCMU audio into customer/agent buffers."""
    if not data or not isinstance(data, (bytes, bytearray)):
        return
    if len(data) % 2 != 0:
        logging.warning(
            "Dropping odd-length binary audio frame (%d bytes)", len(data)
        )
        return
    array = np.frombuffer(data, dtype=np.int8)
    reshaped = array.reshape((len(array) // 2, 2))
    customer_stream.fill_buffer(reshaped[:, 0].tobytes())
    agent_stream.fill_buffer(reshaped[:, 1].tobytes())


def handle_audiohook_session(
    ws: Server,
    agent_stream: Stream,
    customer_stream: Stream,
    ws_lock: Optional[Lock] = None,
    close_event: Optional[Event] = None,
    session_holder: Optional[dict] = None,
):
    """Receive and process Audiohook messages until the session ends.

    Args:
        ws (Server): Websocket server for exchange messages
        agent_stream (Stream): audio stream for the agent channel
        customer_stream (Stream): audio stream for the customer channel
    """
    dialogflow_api = DialogflowAPI()
    audiohook = AudioHook()
    if session_holder is not None:
        session_holder["dialogflow_api"] = dialogflow_api
    logging.info("Audiohook client connected with the interceptor server")
    open_conversation_state = None
    while True:
        data = ws.receive()
        if data is None:
            break
        if isinstance(data, str):
            open_conversation_state, should_break = _handle_text_message(
                data,
                dialogflow_api,
                audiohook,
                agent_stream,
                customer_stream,
                open_conversation_state,
                ws,
                ws_lock=ws_lock,
                close_event=close_event,
                session_holder=session_holder,
            )
            if session_holder is not None:
                session_holder["open_conversation_state"] = open_conversation_state
            if should_break:
                break
        else:
            _handle_audio_frame(data, customer_stream, agent_stream)
