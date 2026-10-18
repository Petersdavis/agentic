# Dockerfile for Android Development Environment
FROM eclipse-temurin:17-jdk-jammy

ARG USER_ID=1000
ARG GROUP_ID=1000
ARG USERNAME=agent

ENV DEBIAN_FRONTEND=noninteractive \
    ANDROID_HOME=/opt/android-sdk \
    ANDROID_SDK_ROOT=/opt/android-sdk \
    GRADLE_HOME=/opt/gradle/gradle-8.7

ENV PATH="${PATH}:${GRADLE_HOME}/bin:${ANDROID_HOME}/cmdline-tools/latest/bin:${ANDROID_HOME}/platform-tools"

# Install essential build tools, git, jq, curl, unzip
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    jq \
    curl \
    wget \
    unzip \
    build-essential \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install Gradle 8.7
RUN mkdir -p /opt/gradle \
    && wget -q https://services.gradle.org/distributions/gradle-8.7-bin.zip -O /tmp/gradle.zip \
    && unzip -q -d /opt/gradle /tmp/gradle.zip \
    && rm /tmp/gradle.zip

# Install Android Command-Line Tools
RUN mkdir -p ${ANDROID_HOME}/cmdline-tools \
    && wget -q https://dl.google.com/android/repository/commandlinetools-linux-11076708_latest.zip -O /tmp/cmdline-tools.zip \
    && unzip -q /tmp/cmdline-tools.zip -d ${ANDROID_HOME}/cmdline-tools \
    && mv ${ANDROID_HOME}/cmdline-tools/cmdline-tools ${ANDROID_HOME}/cmdline-tools/latest \
    && rm /tmp/cmdline-tools.zip

# Accept licenses and install platform-tools, compile SDK 34, and build-tools
RUN yes | sdkmanager --licenses >/dev/null \
    && sdkmanager "platform-tools" "platforms;android-34" "build-tools;34.0.0"

# Create non-root user matching host UID/GID
RUN groupadd --gid ${GROUP_ID} ${USERNAME} || true \
    && useradd --uid ${USER_ID} --gid ${GROUP_ID} -m -s /bin/bash ${USERNAME} || true

# Grant agent user ownership of Android SDK and workspace
RUN mkdir -p /workspace && chown -R ${USERNAME}:${USERNAME} ${ANDROID_HOME} /workspace

WORKDIR /workspace

USER ${USERNAME}

CMD ["/bin/bash"]
