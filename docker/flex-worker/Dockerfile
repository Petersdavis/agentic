# Hybrid worker image for Python, Node.js, and Firebase-oriented workflows.
#
# This image is intended for projects that need to run Python/PDM jobs,
# Firebase CLI tasks, and general-purpose automation in the same container.
FROM python:3.12-slim

ARG USER_ID=1000
ARG GROUP_ID=1000
ARG USERNAME=agent

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PDM_CHECK_UPDATE=false \
    FIREBASE_CLI_TELEMETRY=0 \
    npm_config_update_notifier=false

# Core tooling for Python, Node, Firebase, and general build jobs.
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    default-jre-headless \
    git \
    jq \
    nodejs \
    npm \
    sqlite3 \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

# Install Python project manager and Firebase CLI.
RUN pip install --no-cache-dir pdm \
    && npm install -g firebase-tools

# Create a non-root user that matches host UID/GID when mounted.
RUN if getent group "${GROUP_ID}" >/dev/null 2>&1; then \
        groupmod -n "${USERNAME}" "$(getent group "${GROUP_ID}" | cut -d: -f1)" || true; \
    else \
        groupadd --gid "${GROUP_ID}" "${USERNAME}"; \
    fi \
    && if id -u "${USERNAME}" >/dev/null 2>&1; then \
        usermod -u "${USER_ID}" -g "${GROUP_ID}" "${USERNAME}" || true; \
    else \
        useradd --uid "${USER_ID}" --gid "${GROUP_ID}" -m -s /bin/bash "${USERNAME}"; \
    fi

WORKDIR /workspace

RUN mkdir -p /workspace \
    && chown -R "${USERNAME}:${USERNAME}" /workspace

USER ${USERNAME}

CMD ["/bin/bash"]
