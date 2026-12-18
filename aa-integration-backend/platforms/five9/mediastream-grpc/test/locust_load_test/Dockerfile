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

FROM python:3.15-slim

ENV APP_HOME=/app
ENV PORT=8089
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR $APP_HOME

# 1. Apply OS security updates, install dependencies, and purge compilers.
COPY requirements.txt .
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends build-essential \
    && pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt \
    && apt-get purge -y --auto-remove build-essential \
    && rm -rf /var/lib/apt/lists/*

# 2. Copy the self-contained context (locustfile, local proto/, local audio/)
COPY . .

# 3. Compile protos (when local proto/ is present) and remove build-only packaging tools.
RUN if [ -f ./proto/voice.proto ]; then \
        python -m grpc_tools.protoc \
            -I./proto \
            --python_out=. \
            --grpc_python_out=. \
            ./proto/voice.proto; \
    fi \
    && python -m pip uninstall -y pip setuptools

# 4. Create launcher script and switch to dedicated non-root user.
RUN printf '#!/bin/bash\nset -e\nfor i in {1..3}; do\n  locust -f locustfile.py --worker --master-port 5557 &\ndone\nexec locust -f locustfile.py --master --master-bind-port 5557 --web-host 0.0.0.0 --web-port "${PORT:-8089}"\n' > /app/start.sh \
    && chmod 755 /app/start.sh \
    && groupadd --system appuser \
    && useradd --system --gid appuser --create-home --shell /usr/sbin/nologin appuser \
    && chmod -R a+rX "$APP_HOME"

USER appuser

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8089\")}/', timeout=3)" || exit 1

ENTRYPOINT ["/app/start.sh"]