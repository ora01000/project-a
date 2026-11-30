FROM python:3.12-slim-bookworm

# Optional build secret `extra_ca` (PEM): extra CA for TLS-intercepting proxies at build
# time only (scripts/docker-build-push.sh --extra-ca FILE). It goes into a temp bundle
# that is removed in the same layer, so it is never written into the image.
RUN --mount=type=secret,id=extra_ca,required=false \
    apt-get update \
    && apt-get install -y --no-install-recommends curl jq tzdata vim-tiny librsvg2-bin fontconfig fonts-noto-cjk \
    && cat /etc/ssl/certs/ca-certificates.crt /run/secrets/extra_ca > /tmp/build-ca.pem 2>/dev/null \
       || cp /etc/ssl/certs/ca-certificates.crt /tmp/build-ca.pem \
    && curl --cacert /tmp/build-ca.pem -fsSL -o /tmp/d2.tar.gz "https://github.com/d2lang/d2/releases/download/v0.7.1/d2-v0.7.1-linux-amd64.tar.gz" \
    && tar -xzf /tmp/d2.tar.gz -C /tmp \
    && mv /tmp/d2-v0.7.1/bin/d2 /usr/local/bin/d2 \
    && chmod +x /usr/local/bin/d2 \
    && rm -rf /tmp/d2-v0.7.1 /tmp/d2.tar.gz /tmp/build-ca.pem \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Seoul \
    AGENT_RUNTIME_MODE=mock

COPY pyproject.toml uv.lock ./
RUN --mount=type=secret,id=extra_ca,required=false \
    cat /etc/ssl/certs/ca-certificates.crt /run/secrets/extra_ca > /tmp/build-ca.pem 2>/dev/null \
       || cp /etc/ssl/certs/ca-certificates.crt /tmp/build-ca.pem \
    && SSL_CERT_FILE=/tmp/build-ca.pem uv sync --frozen --no-dev --no-install-project \
    && rm -f /tmp/build-ca.pem

COPY backend ./backend
COPY config ./config
COPY docs/system-prompt ./docs/system-prompt
COPY docs/skill ./docs/skill
# Entire dir (md files may be added/renamed freely; API lists *.md at runtime)
COPY docs/workflow_template ./docs/workflow_template
# Idle-state workflow guide markdown (GET /api/workflow-front)
COPY docs/workflow_front ./docs/workflow_front
COPY RELEASE.md ./RELEASE.md

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONPATH=/app

# OKD restricted SCC: arbitrary UID with GID 0 must write SQLite/logs under /app/data (and WhaTap logs under /app/whatap).
RUN mkdir -p /app/data /app/logs/agents /app/data/user_comm_logs /app/upload /app/whatap/logs \
    && chgrp -R 0 /app \
    && chmod -R g+rwX /app

EXPOSE 8080

COPY docker/backend/docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod +x /docker-entrypoint.sh

ENTRYPOINT ["/docker-entrypoint.sh"]
