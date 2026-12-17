# Firebase Project Agent Guide (`docs/firebase.AGENTS.md`)

This guide governs autonomous agent execution within **Firebase & Full-Stack Node** projects (e.g., `projects/parade`) inside the `agentic` multi-project orchestrator.

---

## 🔥 Project Architecture

Firebase projects typically contain three decoupled tiers:

1. **Security Rules (`firestore.rules`, `storage.rules`)**:
   - Client access validation logic.
   - Tested locally with `@firebase/rules-unit-testing`.
2. **Cloud Functions (`functions/`)**:
   - Backend TypeScript/JavaScript serverless triggers (Auth, Firestore, HTTPS callable).
   - Tested using `firebase-functions-test` against the local emulator suite.
3. **Frontend Application (`frontend/`)**:
   - Web / SPA application interacting with Firebase SDKs configured for emulator ports during development and automated tests.

---

## 🧪 Local Emulator Suite & Deterministic Testing

Agents must **never** make live calls to production Firebase projects. All tests and verification must run against the **Firebase Local Emulator Suite**.

### 1. Emulator Execution Commands
Execute tests deterministically by having Firebase start the emulators, execute the test script, and cleanly shut down:

```bash
# Test Firestore Security Rules
firebase emulators:exec --only firestore "npm --prefix functions test"

# Test Cloud Functions with Firestore & Auth emulators
firebase emulators:exec --only auth,firestore,functions "npm --prefix functions test"

# Run Frontend integration tests against emulators
firebase emulators:exec "npm --prefix frontend test"
```

### 2. Disabling Telemetry & External Calls
Inside the container, telemetry is automatically disabled via `FIREBASE_CLI_TELEMETRY=0`. When writing tests:
- Use `process.env.FIRESTORE_EMULATOR_HOST` and `process.env.FIREBASE_AUTH_EMULATOR_HOST`.
- Mock third-party external APIs (e.g. Stripe, SendGrid, Algolia) inside Cloud Functions tests.

---

## 🐳 Container Execution Pattern

Run tasks inside the isolated `agentic-firebase:latest` container.

### Docker Run Pattern
```bash
docker run --rm \
  -u $(id -u):$(id -g) \
  -v "<ephemeral_workspace_path>:/workspace" \
  -w /workspace \
  -e FIREBASE_CLI_TELEMETRY=0 \
  -e DEEPSEEK_API_KEY="${DEEPSEEK_API_KEY}" \
  -e OPENAI_API_KEY="${OPENAI_API_KEY}" \
  agentic-firebase:latest \
  <command>
```

### Typical Verification Commands:
```bash
# 1. Lint Cloud Functions
npm --prefix functions run lint

# 2. Build Cloud Functions
npm --prefix functions run build

# 3. Execute Rules & Unit Tests
firebase emulators:exec --only firestore,auth "npm --prefix functions test"
```

---

## 📋 Task Lifecycle in Firebase Projects

1. **Planner Agent**:
   - Decomposes deliverables into atomic tasks (e.g. `auth-email-verification`, `functions-es-sync`).
   - Identifies context globs (`functions/src/**`, `firestore.rules`).
2. **Code Writer Agent**:
   - Mounts worktree into `agentic-firebase:latest`.
   - Modifies rules or function implementations.
   - Writes unit/emulator tests.
   - Executes validation command inside the container.
   - Sets `status` to `review` in the SQLite plan store.
3. **Reviewer Agent**:
   - Inspects `git diff`.
   - Runs `docker run ... agentic-firebase:latest npm --prefix functions test`.
   - Confirms tests pass and no live credentials are leaked.
   - Marks task `done`.
