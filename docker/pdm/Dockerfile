# Dockerfile for Python / PDM Development Environment
FROM python:3.14-slim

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

# Align /usr/bin/python* and /usr/lib/python3.14 with /usr/local so host-created
# and container-created Python 3.14 virtualenvs (.venv) are interchangeable.
RUN ln -sf /usr/local/bin/python3.14 /usr/bin/python3.14 \
    && ln -sf /usr/local/bin/python3 /usr/bin/python3 \
    && ln -sf /usr/local/bin/python /usr/bin/python \
    && if [ ! -e /usr/lib/python3.14 ]; then ln -s /usr/local/lib/python3.14 /usr/lib/python3.14; fi

# Install PDM and pytest
RUN pip install --no-cache-dir pdm pytest

# Create non-root user matching host UID/GID
RUN groupadd --gid ${GROUP_ID} ${USERNAME} || true \
    && useradd --uid ${USER_ID} --gid ${GROUP_ID} -m -s /bin/bash ${USERNAME} || true

WORKDIR /workspace

# Set ownership of workspace
RUN chown -R ${USERNAME}:${USERNAME} /workspace

USER ${USERNAME}

# Set default command
CMD ["/bin/bash"]
