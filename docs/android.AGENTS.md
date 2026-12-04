# Android Project Agent Guide (`docs/android.AGENTS.md`)

This guide governs autonomous agent execution within **Android** projects (such as `projects/android_sensor`) inside the `agentic` multi-project orchestrator.

---

## 📱 Project Conventions & Build Lifecycle

### 1. Build & Test Commands
All builds and test suites use the Gradle Wrapper (`./gradlew`) or installed Gradle 8.7:

```bash
# Clean project
./gradlew clean

# Compile and run unit tests (JVM / Robolectric)
./gradlew testDebugUnitTest

# Run code style, static analysis & lint checks
./gradlew lintDebug

# Build debug APK
./gradlew assembleDebug

# Full deterministic check (lint + unit tests)
./gradlew check
```

### 2. Testing Strategy in Headless Containers
- **Unit & Domain Tests**: Place pure Kotlin/Java logic in `src/test/java/` and execute via `./gradlew testDebugUnitTest`.
- **Framework & Android API Tests**: Use [Robolectric](https://robolectric.org/) to simulate the Android runtime environment on the JVM without requiring an Android emulator or physical device.
- **Instrumented Tests (`src/androidTest/`)**: Require a running emulator or connected device via ADB. When running headless in CI/containers, rely primarily on Robolectric and unit tests for automated validation.

### 3. Build Outputs & Cache Conventions
- **Build Output**: `app/build/outputs/apk/debug/app-debug.apk`
- **Lint Reports**: `app/build/reports/lint-results-debug.html`
- **Test Reports**: `app/build/reports/tests/testDebugUnitTest/`
- **Ignored Directories**: Always ensure `.gradle/`, `build/`, `app/build/`, and `local.properties` are listed in `.gitignore`.

---

## 🐳 Container Execution Pattern

Execute all tasks inside the isolated `agentic-android:latest` container.

### Environment & SDK Paths:
- `ANDROID_HOME`: `/opt/android-sdk`
- `GRADLE_HOME`: `/opt/gradle/gradle-8.7`
- Java Runtime: OpenJDK 17

### Docker Run Pattern:
```bash
docker run --rm \
  -u $(id -u):$(id -g) \
  -v "<ephemeral_workspace_path>:/workspace" \
  -v "${HOME}/.gradle:/workspace/.gradle" \
  -w /workspace \
  -e GRADLE_USER_HOME=/workspace/.gradle \
  -e DEEPSEEK_API_KEY="${DEEPSEEK_API_KEY}" \
  -e OPENAI_API_KEY="${OPENAI_API_KEY}" \
  agentic-android:latest \
  <command>
```

> [!TIP]
> Mounting host `${HOME}/.gradle` to `/workspace/.gradle` preserves Gradle dependency caches across container invocations, dramatically speeding up consecutive task builds.

---

## 📋 Task Lifecycle in Android Projects

1. **Planner Agent**:
   - Decomposes Android deliverables into atomic units (e.g., `domain-data-model`, `storage-layer`, `sensor-discovery`).
   - Identifies context paths (`app/src/main/java/**`, `app/src/test/java/**`, `build.gradle.kts`).
2. **Code Writer Agent**:
   - Mounts ephemeral worktree into `agentic-android:latest`.
   - Implements code and Robolectric/JVM unit tests.
   - Runs validation command:
     ```bash
     ./gradlew testDebugUnitTest
     ```
   - Sets `status` to `review` in the SQLite plan store.
3. **Reviewer Agent**:
   - Inspects `git diff`.
   - Runs `docker run ... agentic-android:latest ./gradlew check`.
   - Verifies tests pass and commit adheres to project conventions.
   - Sets `status` to `done`.
