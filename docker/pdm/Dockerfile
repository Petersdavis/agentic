# Dockerfile for Python / PDM Development Environment
FROM python:3.12-slim

ARG USER_ID=1000
ARG GROUP_ID=1000
ARG USERNAME=agent

# Avoid interactive prompts during apt install
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PDM_CHECK_UPDATE=false

# Install core build dependencies, git, jq, and utilities
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    jq \
    curl \
    build-essential \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install PDM
RUN pip install --no-cache-dir pdm

# Create non-root user matching host UID/GID
RUN groupadd --gid ${GROUP_ID} ${USERNAME} || true \
    && useradd --uid ${USER_ID} --gid ${GROUP_ID} -m -s /bin/bash ${USERNAME} || true

WORKDIR /workspace

# Set ownership of workspace
RUN chown -R ${USERNAME}:${USERNAME} /workspace

USER ${USERNAME}

# Set default command
CMD ["/bin/bash"]
