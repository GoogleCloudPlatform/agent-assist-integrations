#!/usr/bin/env bash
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

set -e

if [ -f .env ]; then
  source .env
else
  echo "Error: .env file not found." >&2
  exit 1
fi

if [ -z "$SERVICE_REGION" ]; then
  echo "Error: SERVICE_REGION is not set. Check your .env file." >&2
  exit 1
fi


echo $SERVICE_REGION
echo $GCP_PROJECT_ID
echo $VOICE_INTERCEPTOR_SERVICE
gcloud config set project $GCP_PROJECT_ID
gcloud services enable secretmanager.googleapis.com --quiet
# Find the redis port and redis IP address by instance id
export REDISHOST=`gcloud redis instances describe $REDIS_INSTANCE_ID --region $SERVICE_REGION --format 'value(host)'`
export REDISPORT=`gcloud redis instances describe $REDIS_INSTANCE_ID --region $SERVICE_REGION --format 'value(port)'`

echo $REDISHOST
echo $REDISPORT

# create service account for audiohook connector
service_account="$SERVICE_ACCOUNT@$GCP_PROJECT_ID.iam.gserviceaccount.com"
echo $service_account
if [[ "$service_account" = \
  `gcloud iam service-accounts list --filter=$service_account --format='value(EMAIL)'` ]]; then
  echo "Skip creating service account $service_account as it exists."
else
  gcloud iam service-accounts create $SERVICE_ACCOUNT \
  --description='Genesys cloud audiohook interceptor service account, have dialogflow API access' \
  --display-name='Genesys cloud audiohook interceptor service account'
fi

# Add necessary IAM roles for AudioHook Interceptor service account.
gcloud projects add-iam-policy-binding $GCP_PROJECT_ID \
  --member="serviceAccount:$service_account" \
  --role='roles/redis.editor' \
  --condition="None"
gcloud projects add-iam-policy-binding $GCP_PROJECT_ID \
  --member="serviceAccount:$service_account" \
  --role='roles/vpcaccess.user' \
  --condition="None"
gcloud projects add-iam-policy-binding $GCP_PROJECT_ID \
  --member="serviceAccount:$service_account" \
  --role='roles/compute.viewer' \
  --condition="None"
gcloud projects add-iam-policy-binding $GCP_PROJECT_ID \
  --member="serviceAccount:$service_account" \
  --role='roles/secretmanager.secretAccessor' \
  --condition="None"
gcloud projects add-iam-policy-binding $GCP_PROJECT_ID \
  --member="serviceAccount:$service_account" \
  --role='roles/dialogflow.agentAssistClient' \
  --condition="None"

# Fallback for variable naming differences between .env files
export API_KEY=${API_KEY:-${AUDIOHOOK_API_KEY:-}}
export CLIENT_SECRET=${CLIENT_SECRET:-${AUDIOHOOK_CLIENT_SECRET:-}}
export API_KEY_SECRET_NAME=${API_KEY_SECRET_NAME:-audiohook-api-key}
export CLIENT_SECRET_NAME=${CLIENT_SECRET_NAME:-audiohook-client-secret}
export REDIS_TLS_ENABLED=${REDIS_TLS_ENABLED:-false}
export REDIS_CA_CERT_SECRET_NAME=${REDIS_CA_CERT_SECRET_NAME:-aa-integration-redis-ca-cert}
SECRET_REGION=${CLOUD_RUN_SERVICE_REGION:-$SERVICE_REGION}

# Ensures a Secret Manager secret exists and prints its pinned numeric version.
sync_secret() {
  local secret_name="$1"
  local secret_value="$2"
  local project_id="$3"
  local region="$4"
  local err ver_name latest_ver_name latest_ver existing_val

  if ! err=$(gcloud secrets describe "$secret_name" --project="$project_id" 2>&1 >/dev/null); then
    if [[ "$err" != *"NOT_FOUND"* ]]; then
      echo "$err" >&2
      return 1
    fi
    if [[ -z "$secret_value" ]]; then
      return 0
    fi
    local rep_flags=(--replication-policy=automatic)
    if [[ -n "$region" ]]; then
      rep_flags=(--replication-policy=user-managed --locations="$region")
    fi
    gcloud secrets create "$secret_name" \
      --project="$project_id" \
      "${rep_flags[@]}" \
      --quiet >/dev/null || return 1
  fi

  latest_ver_name=$(gcloud secrets versions list "$secret_name" \
    --project="$project_id" \
    --filter="state=ENABLED" \
    --sort-by="~createTime" \
    --limit=1 \
    --format="value(name)") || return 1
  latest_ver="${latest_ver_name##*/}"

  if [[ -n "$secret_value" ]]; then
    if [[ -n "$latest_ver" ]] && \
       existing_val=$(gcloud secrets versions access "$latest_ver" --secret="$secret_name" --project="$project_id" 2>/dev/null && printf x) && \
       [[ "$existing_val" == "${secret_value}x" ]]; then
      printf '%s' "$latest_ver"
      return 0
    fi
    ver_name=$(printf '%s' "$secret_value" | gcloud secrets versions add "$secret_name" \
      --project="$project_id" \
      --data-file=- \
      --format="value(name)") || return 1
    printf '%s' "${ver_name##*/}"
    return 0
  fi

  printf '%s' "$latest_ver"
}

SECRETS=()
for spec in "API_KEY:API_KEY_SECRET_NAME:API_KEY" "CLIENT_SECRET:CLIENT_SECRET_NAME:CLIENT_SECRET"; do
  IFS=':' read -r env_var name_var val_var <<< "$spec"
  ver=$(sync_secret "${!name_var}" "${!val_var}" "$GCP_PROJECT_ID" "$SECRET_REGION") || exit 1
  if [[ -n "$ver" ]]; then
    SECRETS+=("${env_var}=${!name_var}:${ver}")
  fi
done

REDIS_TLS_RUN_ARGS=()
if [[ "$(printf '%s' "$REDIS_TLS_ENABLED" | tr '[:upper:]' '[:lower:]')" == "true" ]]; then
  SECRETS+=("/secret/redis_ca_cert.pem=${REDIS_CA_CERT_SECRET_NAME}:latest")
  REDIS_TLS_RUN_ARGS+=(
    --set-env-vars REDIS_TLS_ENABLED=true
    --set-env-vars REDIS_CA_CERT_PATH=/secret/redis_ca_cert.pem
  )
fi

AUDIOHOOK_SECRET_FLAGS=(--clear-secrets)
if [ "${#SECRETS[@]}" -gt 0 ]; then
  AUDIOHOOK_SECRET_FLAGS=(--set-secrets="$(IFS=,; echo "${SECRETS[*]}")")
fi

GKA_RUN_ARGS=()
if [[ -z "${GCP_PROJECT_NUMBER:-}" && -n "${GCP_PROJECT_ID:-}" ]]; then
  GCP_PROJECT_NUMBER=$(gcloud projects describe "$GCP_PROJECT_ID" --format='value(projectNumber)' 2>/dev/null || true)
fi
if [[ "${GCP_PROJECT_NUMBER:-}" =~ ^[0-9]+$ ]]; then
  GKA_RUN_ARGS+=(--set-env-vars "GCP_PROJECT_NUMBER=${GCP_PROJECT_NUMBER}")
fi
if [[ -n "${DATASTORE_ID:-}" ]]; then
  GKA_RUN_ARGS+=(--set-env-vars "DATASTORE_ID=${DATASTORE_ID}")
fi
if [[ -n "${DATASTORE_LOCATION:-}" ]]; then
  GKA_RUN_ARGS+=(--set-env-vars "DATASTORE_LOCATION=${DATASTORE_LOCATION}")
fi
if [[ -n "${LANGUAGE_CODE:-}" ]]; then
  GKA_RUN_ARGS+=(--set-env-vars "LANGUAGE_CODE=${LANGUAGE_CODE}")
fi
if [[ -n "${DEFAULT_LOB:-}" ]]; then
  GKA_RUN_ARGS+=(--set-env-vars "DEFAULT_LOB=${DEFAULT_LOB}")
fi

# Cloud Run settings for long-lived Audiohook websockets:
# --timeout 3600: Cloud Run request timeout (maximum). Each call is one
#   websocket request, so this is the maximum call duration.
# --concurrency 8: maximum calls per instance. Must be lower than the gunicorn
#   thread count (GUNICORN_THREADS=10 in the Dockerfile) so that every routed
#   call gets a thread and 2 threads stay free for the liveness probe.
# --no-cpu-throttling: the streaming threads keep sending audio to Dialogflow
#   between websocket messages, so CPU must stay allocated.
# --liveness-probe on /healthz: served by the gunicorn worker, so Cloud Run
#   restarts the instance if the worker stops accepting connections. A TCP
#   probe cannot detect this because the gunicorn master keeps the port open.
#   Paused or silent calls do not affect the probe.
gcloud run deploy $VOICE_INTERCEPTOR_SERVICE\
  --source . \
  --platform managed \
  --service-account=$service_account \
  --port 443 \
  --min-instances=1 \
  --allow-unauthenticated \
  --vpc-connector=$VPC_CONNECTOR_NAME  \
  --timeout 3600 \
  --concurrency 8 \
  --no-cpu-throttling \
  --liveness-probe=httpGet.path=/healthz,periodSeconds=10,timeoutSeconds=5,failureThreshold=3 \
  --region $CLOUD_RUN_SERVICE_REGION \
  "${AUDIOHOOK_SECRET_FLAGS[@]}" \
  --set-env-vars GCP_PROJECT_ID=$GCP_PROJECT_ID \
  --set-env-vars SERVICE_REGION=$SERVICE_REGION \
  --set-env-vars CONVERSATION_PROFILE_NAME=$CONVERSATION_PROFILE_NAME \
  --set-env-vars UI_CONNECTOR=$UI_CONNECTOR \
  --set-env-vars REDISPORT=$REDISPORT \
  --set-env-vars REDISHOST=$REDISHOST \
  "${REDIS_TLS_RUN_ARGS[@]}" \
  "${GKA_RUN_ARGS[@]}"