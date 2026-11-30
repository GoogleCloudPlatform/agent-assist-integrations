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

# Syncs Five9 Secret Manager secrets, grants secretAccessor to the Cloud Run
# runtime service account, and prints a --set-secrets argument value.

set -euo pipefail

service_name="${1:?Service name required}"
api_key_mode="${2:-required}"

: "${PROJECT_ID:?Error: PROJECT_ID missing}"
: "${REGION:?Error: REGION missing}"

trust_secret_name="${FIVE9_TRUST_TOKEN_SECRET_NAME:-five9-trust-token}"
api_key_secret_name="${FIVE9_API_KEY_SECRET_NAME:-five9-api-key}"

gcloud services enable secretmanager.googleapis.com \
  --project="$PROJECT_ID" \
  --quiet

# Resolve the Cloud Run runtime service account (defaults to Compute Engine default SA).
project_number=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)') || exit 1
runtime_sa=$(gcloud run services describe "$service_name" \
  --region="$REGION" \
  --project="$PROJECT_ID" \
  --format='value(spec.template.spec.serviceAccountName)' 2>/dev/null || true)
if [[ -z "$runtime_sa" ]]; then
  runtime_sa="${project_number}-compute@developer.gserviceaccount.com"
fi

sync_secret() {
  local secret_name="$1"
  local secret_value="$2"
  local err ver_name latest_ver_name latest_ver existing_val

  if ! err=$(gcloud secrets describe "$secret_name" --project="$PROJECT_ID" 2>&1 >/dev/null); then
    if [[ "$err" != *"NOT_FOUND"* ]]; then
      echo "$err" >&2
      return 1
    fi
    if [[ -z "$secret_value" ]]; then
      return 0
    fi
    gcloud secrets create "$secret_name" \
      --project="$PROJECT_ID" \
      --replication-policy=user-managed \
      --locations="$REGION" \
      --quiet >/dev/null || return 1
  fi

  latest_ver_name=$(gcloud secrets versions list "$secret_name" \
    --project="$PROJECT_ID" \
    --filter="state=ENABLED" \
    --sort-by="~createTime" \
    --limit=1 \
    --format="value(name)") || return 1
  latest_ver="${latest_ver_name##*/}"

  if [[ -n "$secret_value" ]]; then
    if [[ -n "$latest_ver" ]] && \
       existing_val=$(gcloud secrets versions access "$latest_ver" --secret="$secret_name" --project="$PROJECT_ID" 2>/dev/null && printf x) && \
       [[ "$existing_val" == "${secret_value}x" ]]; then
      printf '%s' "$latest_ver"
      return 0
    fi
    ver_name=$(printf '%s' "$secret_value" | gcloud secrets versions add "$secret_name" \
      --project="$PROJECT_ID" \
      --data-file=- \
      --format="value(name)") || return 1
    printf '%s' "${ver_name##*/}"
    return 0
  fi

  printf '%s' "$latest_ver"
}

secrets=()

attach_secret() {
  local env_var="$1"
  local secret_name="$2"
  local secret_value="$3"
  local required="$4"

  local version
  version=$(sync_secret "$secret_name" "$secret_value") || exit 1
  if [[ -z "$version" ]]; then
    if [[ "$required" == "true" ]]; then
      echo "Error: $env_var is not set and secret '$secret_name' has no enabled versions." >&2
      exit 1
    fi
    return 0
  fi

  gcloud secrets add-iam-policy-binding "$secret_name" \
    --project="$PROJECT_ID" \
    --member="serviceAccount:$runtime_sa" \
    --role="roles/secretmanager.secretAccessor" \
    --condition=None \
    --quiet >/dev/null

  secrets+=("${env_var}=${secret_name}:${version}")
}

require_api_key="false"
if [[ "$api_key_mode" == "required" ]]; then
  require_api_key="true"
fi

attach_secret "FIVE9_TRUST_TOKEN" "$trust_secret_name" "${FIVE9_TRUST_TOKEN:-}" "true"
attach_secret "FIVE9_API_KEY" "$api_key_secret_name" "${FIVE9_API_KEY:-}" "$require_api_key"

IFS=,
printf '%s' "${secrets[*]}"
