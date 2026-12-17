# Dockerfile for Firebase & Full-Stack Node Development Environment
FROM node:20-slim

ARG USER_ID=1000
ARG GROUP_ID=1000
ARG USERNAME=agent

ENV DEBIAN_FRONTEND=noninteractive \
    FIREBASE_CLI_TELEMETRY=0

# Install Java JRE (required for Firebase Local Emulator Suite), git, jq, curl
RUN apt-get update && apt-get install -y --no-install-recommends \
    default-jre-headless \
    git \
    jq \
    curl \
    ca-certificates \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

# Install Firebase CLI globally
RUN npm install -g firebase-tools

# Adjust or create user matching host UID/GID
RUN if id -u node >/dev/null 2>&1; then \
        if [ "$USER_ID" = "1000" ] && [ "$GROUP_ID" = "1000" ]; then \
            usermod -l ${USERNAME} node && groupmod -n ${USERNAME} node; \
        else \
            useradd --uid ${USER_ID} --gid ${GROUP_ID} -m -s /bin/bash ${USERNAME}; \
        fi \
    else \
        groupadd --gid ${GROUP_ID} ${USERNAME} || true && \
        useradd --uid ${USER_ID} --gid ${GROUP_ID} -m -s /bin/bash ${USERNAME} || true; \
    fi

WORKDIR /workspace

# Set ownership of workspace and global npm directory
RUN mkdir -p /workspace && chown -R ${USERNAME}:${USERNAME} /workspace

USER ${USERNAME}

CMD ["/bin/bash"]
