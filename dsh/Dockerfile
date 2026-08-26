# Per-user DeepSeek Harness runtime, built from the official npm package.
#
# Built here rather than pulled from a community image so the only thing we have
# to trust is `@deepseek-ai/dsh` itself, and so the image carries exactly the
# tools the agent should have — no Chromium, no VNC desktop.
FROM node:24-bookworm-slim

ARG DSH_VERSION=0.1.1-rc.2

# Tools the agent uses through its bash tool. Keep this list deliberate: every
# binary here is something a user's agent can run.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        git \
        jq \
        less \
        procps \
        python3 \
        ripgrep \
        tini \
        unzip \
    && rm -rf /var/lib/apt/lists/*

RUN npm install -g "@deepseek-ai/dsh@${DSH_VERSION}" \
    && npm cache clean --force

COPY web.patch.yml /opt/dsh/web.patch.yml

ENV DSH_HOME=/home/node/.dsh \
    DSH_TELEMETRY_DISABLED=1 \
    HOME=/workspace \
    NODE_ENV=production \
    XDG_CACHE_HOME=/tmp/.cache \
    XDG_CONFIG_HOME=/tmp/.config \
    XDG_DATA_HOME=/tmp/.local/share

RUN mkdir -p /home/node/.dsh /workspace \
    && chown -R node:node /home/node /workspace

USER node
WORKDIR /workspace

# Pre-warm the profile: the first `dsh web` materialises ~200MB of profile
# dependencies under $DSH_HOME. Doing it at build time means a fresh named
# volume inherits the populated directory (Docker copies image content into an
# empty volume), so a user's first request is a few seconds, not a few minutes.
RUN set -eu; \
    dsh web --patch /opt/dsh/web.patch.yml --no-open & \
    pid=$!; \
    for i in $(seq 1 180); do \
        if curl -sf -o /dev/null http://127.0.0.1:3080/; then break; fi; \
        if ! kill -0 "$pid" 2>/dev/null; then echo "dsh exited during pre-warm" >&2; exit 1; fi; \
        sleep 1; \
    done; \
    curl -sf -o /dev/null http://127.0.0.1:3080/ || { echo "pre-warm timed out" >&2; exit 1; }; \
    kill -TERM "$pid"; \
    wait "$pid" 2>/dev/null || true; \
    rm -rf /tmp/.cache /tmp/.config

EXPOSE 3080

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=12 \
    CMD curl -sf -o /dev/null http://127.0.0.1:3080/ || exit 1

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["dsh", "web", "--patch", "/opt/dsh/web.patch.yml", "--no-open"]
