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

"""Module used for managing all environmental variables
"""
import json
import logging
import math
import os
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import timedelta, timezone, tzinfo
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

# # Comment out for local dev
# from dotenv import load_dotenv
# load_dotenv()  # Load environment variables from .env file

# Queue / DNIS to Business Unit (LOB) & ConversationProfile Mapping.
# Set the QUEUE_CONFIG_JSON environment variable to map queueIds, LOB keys, or
# trailing 8-digit DNIS suffixes to {"lob": "...", "conversation_profile": "..."}.
DEFAULT_QUEUE_CONFIG = {
    "default": {
        "lob": os.environ.get("DEFAULT_LOB", "default"),
        "conversation_profile": os.environ.get("CONVERSATION_PROFILE_NAME"),
    },
}


def parse_queue_config() -> Dict[str, Any]:
    """Parses QUEUE_CONFIG_JSON from environment or returns DEFAULT_QUEUE_CONFIG.
    If QUEUE_CONFIG_JSON does not define a "default" entry, the "default" entry
    from DEFAULT_QUEUE_CONFIG (DEFAULT_LOB / CONVERSATION_PROFILE_NAME) is added.
    """
    raw_json = os.environ.get("QUEUE_CONFIG_JSON")
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if not isinstance(parsed, dict):
                raise ValueError("QUEUE_CONFIG_JSON must be a JSON object")
            parsed = {str(k).strip(): v for k, v in parsed.items()}
            parsed.setdefault("default", DEFAULT_QUEUE_CONFIG["default"])
            logger.info("Loaded QUEUE_CONFIG_JSON keys: %s", list(parsed.keys()))
            return parsed
        except Exception as e:
            logger.error(
                "Failed to parse QUEUE_CONFIG_JSON, falling back to defaults: %s", e
            )
    return DEFAULT_QUEUE_CONFIG


def _validate_boost_spec_entry(entry: Any) -> Optional[Dict[str, Any]]:
    """Validates a single conditionBoostSpec object for SearchConfig.boostSpecs."""
    if not isinstance(entry, dict):
        return None
    condition = entry.get("condition")
    boost = entry.get("boost")
    if not isinstance(condition, str) or not condition.strip():
        return None
    if isinstance(boost, bool) or not isinstance(boost, (int, float)):
        return None
    if not (-1.0 <= boost <= 1.0) or boost == 0:
        return None
    boost_float = float(boost)
    if not math.isfinite(boost_float):
        return None
    return {"condition": condition.strip(), "boost": boost_float}


def parse_gka_boost_specs(raw_json: Optional[str] = None) -> List[Dict[str, Any]]:
    """Parses GKA_BOOST_SPECS_JSON into validated Vertex AI Search conditionBoostSpecs.

    Expected JSON format: [{"condition": "<filter expr>", "boost": <float in [-1.0, 1.0], != 0.0>}].
    Returns an empty list when unset or invalid so search configuration stays backward-compatible.
    """
    raw = os.environ.get("GKA_BOOST_SPECS_JSON") if raw_json is None else raw_json
    if not raw or not str(raw).strip():
        return []
    try:
        parsed = json.loads(raw)
    except Exception as exc:
        logger.warning("Failed to parse GKA_BOOST_SPECS_JSON; ignoring boost specs: %s", repr(exc))
        return []
    if not isinstance(parsed, list):
        logger.warning("GKA_BOOST_SPECS_JSON must be a JSON list; ignoring boost specs")
        return []
    valid_specs: List[Dict[str, Any]] = []
    for entry in parsed:
        validated = _validate_boost_spec_entry(entry)
        if validated is None:
            logger.warning("Skipping invalid GKA_BOOST_SPECS_JSON entry: %s", repr(entry))
        else:
            valid_specs.append(validated)
    return valid_specs


@dataclass
class AudiohookConfig:
    """Loading the environmental variables
    """
    conversation_profile_name: str
    project_id: str
    ui_connector_endpoint: str
    redis_host: str
    redis_port: Optional[int]
    project_number: Optional[str] = field(default=None)
    redis_ca_cert_path: str = field(default='/secret/redis/redis_ca_cert.pem')
    redis_ca_cert_pem: str = field(default='')
    redis_password_path: str = field(default='/secret/redis-auth/redis_password')
    redis_password: str = field(default='')
    datastore_id: Optional[str] = field(default=None)
    datastore_location: Optional[str] = field(default=None)
    gka_boost_specs: List[Dict[str, Any]] = field(default_factory=parse_gka_boost_specs)
    language_code: str = field(default="ja")
    conversation_timezone: str = field(default="Asia/Tokyo")
    api_key: Optional[str] = field(default=None)
    client_secret: Optional[str] = field(default=None)
    log_level: str = field(default='INFO')
    timeout: int = field(default=2)
    rate: int = field(default=8000)
    chunk_size: int = field(default=1600)
    max_lookback: int = field(default=3)
    queue_config: Dict[str, Any] = field(default_factory=parse_queue_config)

    def __post_init__(self):
        """The os.environ can possibly return NONE value, need a post process to handle missing values"""
        if self.conversation_profile_name is None:
            raise ValueError(
                "Environment Variable CONVERSATION_PROFILE_NAME for Audiohook monitor is missing")
        if self.project_id is None:
            raise ValueError(
                "Environment Variable GCP_PROJECT_ID for Audiohook monitor is missing")
        if self.ui_connector_endpoint is None:
            raise ValueError(
                "Environment Variable UI_CONNECTOR for Audiohook monitor is missing")
        if self.redis_host is None:
            raise ValueError(
                "Environment Variable REDISHOST for Audiohook monitor is missing")
        if self.redis_port is None:
            raise ValueError(
                "Environment Variable REDISPORT for Audiohook monitor is missing")

        if not self.api_key and not self.client_secret:
            logger.warning(
                "Neither API_KEY nor CLIENT_SECRET is set. AudioHook WebSocket endpoint will run in unauthenticated mode."
            )
        elif self.api_key and not self.client_secret:
            logger.info(
                "API_KEY is configured for header validation. CLIENT_SECRET is unconfigured (RFC 9421 HMAC signatures will not be verified)."
            )
        elif self.client_secret:
            logger.info(
                "CLIENT_SECRET is configured. AudioHook will enforce RFC 9421 HMAC-SHA256 signature verification on incoming handshakes."
            )


redis_port_env = os.environ.get('REDISPORT')
config = AudiohookConfig(
    api_key=os.environ.get("API_KEY") or os.environ.get("AUDIOHOOK_API_KEY"),
    client_secret=os.environ.get("CLIENT_SECRET") or os.environ.get("AUDIOHOOK_CLIENT_SECRET"),
    conversation_profile_name=os.environ.get("CONVERSATION_PROFILE_NAME"),
    project_id=os.environ.get("GCP_PROJECT_ID"),
    project_number=os.environ.get("GCP_PROJECT_NUMBER"),
    ui_connector_endpoint=os.environ.get("UI_CONNECTOR"),
    redis_host=os.environ.get('REDISHOST'),
    redis_port=int(redis_port_env) if redis_port_env is not None else None,
    redis_ca_cert_path=(os.environ.get('REDIS_CA_CERT_PATH')
                        or '/secret/redis/redis_ca_cert.pem'),
    redis_ca_cert_pem=os.environ.get('REDIS_CA_CERT_PEM', ''),
    redis_password_path=(os.environ.get('REDIS_PASSWORD_PATH')
                         or '/secret/redis-auth/redis_password'),
    redis_password=os.environ.get('REDIS_PASSWORD', ''),
    log_level=os.environ.get('LOG_LEVEL', 'INFO'),
    datastore_id=os.environ.get("DATASTORE_ID"),
    datastore_location=os.environ.get("DATASTORE_LOCATION"),
    language_code=os.environ.get("LANGUAGE_CODE", "ja"),
    conversation_timezone=os.environ.get("CONVERSATION_TIMEZONE", "Asia/Tokyo"),
)


_DEFAULT_FALLBACK_TZ = timezone(timedelta(hours=9))


def get_conversation_timezone() -> tzinfo:
    """Returns the configured IANA timezone for Message #0 banners (default Asia/Tokyo)."""
    tz_name = (config.conversation_timezone or "").strip() or "Asia/Tokyo"
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        logger.warning(
            "Invalid CONVERSATION_TIMEZONE=%s; falling back to UTC+09:00",
            repr(tz_name),
        )
        return _DEFAULT_FALLBACK_TZ

_METADATA_RETRY_COOLDOWN_SECONDS = 60.0
_project_number_lock = threading.Lock()
_cached_project_number: Optional[str] = None
_last_metadata_failure_ts: Optional[float] = None


def _is_numeric_project_id(value: Optional[str]) -> bool:
    return isinstance(value, str) and bool(value) and value.isascii() and value.isdigit()


def _fetch_cloud_run_project_number(timeout: float = 1.5) -> Optional[str]:
    """Fetches numeric GCP project number from the GCE/Cloud Run metadata server."""
    if not os.environ.get("K_SERVICE"):
        return None
    req = urllib.request.Request(
        "http://metadata.google.internal/computeMetadata/v1/project/numeric-project-id",
        headers={"Metadata-Flavor": "Google"},
    )
    try:
        # Public Cloud Run link-local metadata server only serves HTTP.
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
            val = resp.read().decode("utf-8").strip()
            if _is_numeric_project_id(val):
                return val
            logger.warning("Unexpected non-numeric project ID from metadata server: %s", repr(val))
            return None
    except Exception as exc:
        logger.warning(
            "Could not resolve numeric project ID from metadata server "
            "(set GCP_PROJECT_NUMBER env var to avoid metadata lookup): %s",
            repr(exc),
        )
        return None


def get_project_number() -> Optional[str]:
    """Returns configured GCP_PROJECT_NUMBER or auto-discovers it on Cloud Run.

    Successful metadata lookups are cached for the process lifetime; transient
    failures are retried after _METADATA_RETRY_COOLDOWN_SECONDS.
    """
    global _cached_project_number, _last_metadata_failure_ts
    configured = (config.project_number or "").strip() if config.project_number else ""
    if configured:
        if _is_numeric_project_id(configured):
            return configured
        logger.warning("Ignoring non-numeric GCP_PROJECT_NUMBER=%s", repr(configured))
    if not os.environ.get("K_SERVICE"):
        return None
    with _project_number_lock:
        if _cached_project_number is not None:
            return _cached_project_number
        now = time.monotonic()
        if (
            _last_metadata_failure_ts is not None
            and (now - _last_metadata_failure_ts) < _METADATA_RETRY_COOLDOWN_SECONDS
        ):
            return None
        resolved = _fetch_cloud_run_project_number()
        if resolved is not None:
            _cached_project_number = resolved
            _last_metadata_failure_ts = None
        else:
            _last_metadata_failure_ts = now
        return _cached_project_number
