# 0010 — Multi-panel console delivery technology

- **Status:** accepted
- **Date:** 2026-12-20
- **Scope:** agentic repository (console delivery technology, host and display
  requirements, packaging and dependency footprint, and the constraints it places
  on the three-panel shell, the panels, the refresh loop and the entrypoint)
- **Related:** `docs/decisions/0002-run-board-ui.md`,
  `docs/decisions/0001-run-registry-contracts.md`,
  `docs/operations/run-observability.md`, `src/ui/run_board.py`,
  `src/ui/run_board_data.py`, `src/cli/cli.py`, `pyproject.toml`, `pdm.lock`

## Decision summary

The five labelled fields below are machine-read by downstream tasks and tests:
one field per line, label first, value after the colon.

Selected technology: terminal multi-pane application built on prompt_toolkit
Primary import module: prompt_toolkit
New runtime dependency: none
Display requirement: terminal only
Packaging impact: none — prompt-toolkit>=3.0.53 is already a declared runtime dependency in pyproject.toml and already locked at 3.0.53 in pdm.lock, so no package is added, pyproject.toml and pdm.lock are unchanged, and no console-script entry point is introduced

## Context

The console is a keyboard-driven, three-panel view of the run registry that
`docs/decisions/0001-run-registry-contracts.md` fixes (`runs` and `run_events`)
and that `docs/decisions/0002-run-board-ui.md` already renders in a single pane.
The three panels are the **run list**, the **run detail**, and the
**event/timeline stream**; the operator navigates them with the keyboard while a
refresh loop re-reads the registry on an interval. This document decides the one
question that has to be settled before any of that code is written: **what
technology delivers the console**.

The repo facts this decision builds on, all verified in this workspace:

- **`prompt_toolkit` is already the repository's only UI stack.**
  `src/cli/cli.py` imports `PromptSession`, `InMemoryHistory` and `KeyBindings`
  for the interactive slash-command loop, and `src/ui/run_board.py` already
  builds a full-screen `prompt_toolkit` `Application` (`_run_interactive`) whose
  layout is an `HSplit` of `Window`/`FormattedTextControl` panes and whose live
  refresh is a single `app.create_background_task(...)` started from the
  `pre_run` callback, repainting with `event.app.invalidate()`.
- **`prompt-toolkit>=3.0.53` is already a declared runtime dependency** in
  `pyproject.toml` (`[project].dependencies`), and `pdm.lock` already carries
  `prompt-toolkit` at `3.0.53` in group `default` with a single runtime
  dependency of its own (`wcwidth>=0.1.4`). The package is pure Python; there is
  no C extension in it. `prompt_toolkit.__version__` reports `3.0.53` inside the
  provisioned container.
- **No desktop GUI toolkit is present anywhere.** Nothing in `src/`, `tests/`,
  `pyproject.toml` or `pdm.lock` references `tkinter`, `PySide6`, `PyQt6`, `wx`
  or `gi`; the lockfile contains none of them. `tkinter`, the
  standard-library GUI toolkit and therefore the cheapest form of the GUI option,
  is **not usable in the provisioned container**: `import tkinter` fails with
  `ImportError: libtk8.6.so: cannot open shared object file: No such file or
  directory` (the Tcl/Tk shared libraries are not in the image), and it is not
  importable from this worktree's virtualenv at all
  (`ModuleNotFoundError: No module named 'tkinter'`).
- **There is no display server in the environment the console has to run in.**
  Inside the provisioned container `DISPLAY` and `WAYLAND_DISPLAY` are both
  unset, and neither `Xvfb` nor `xvfb-run` is installed. The developer host does
  export `DISPLAY=:0` and `WAYLAND_DISPLAY=wayland-0`, which is exactly the trap
  a display-dependent choice walks into: it works on the machine it was written
  on and nowhere the work actually runs.
- **There is no installed console script.** `[project.scripts]` is absent from
  `pyproject.toml` and `[tool.pdm]` sets `distribution = false`;
  `docs/operations/run-observability.md` already records that `agentic` in the
  usage strings is an **argparse prog name, not an installed console script**.
- **Headless testing of `prompt_toolkit` is already proven in this repo.**
  `tests/test_run_board_ui.py` drives the real interactive panel with
  `with create_pipe_input() as pipe: with create_app_session(input=pipe, output=DummyOutput()):`
  and pre-fed keystrokes (`pipe.send_text("\x1b[B")`, `pipe.send_text("q")`). A
  three-pane `Application` (`HSplit` of two panes, `q` to quit) was run the same
  way inside the provisioned container with `DISPLAY` unset and exited cleanly.

## Decision

**The multi-panel console is a terminal multi-pane application built on
`prompt_toolkit`: one `prompt_toolkit.Application` whose layout is composed from
`prompt_toolkit.layout` containers (`HSplit` / `VSplit` over `Window` and
`FormattedTextControl`), whose pane focus and within-pane movement are
`KeyBindings`, whose live refresh is a single `asyncio` background task created
in the application's `pre_run` callback, and which is delivered as plain Python
imported by the existing CLI — no display server, no desktop toolkit, and no new
runtime dependency. A desktop GUI toolkit is rejected.**

## 1. The two candidates

### (a) Terminal multi-pane application built on `prompt_toolkit`

One `Application(Layout(HSplit([...])), key_bindings=..., full_screen=True)`
hosted in the operator's existing terminal session. The three panels are
`prompt_toolkit` containers of `Window`s, each showing a `FormattedTextControl`
that renders from the tick's snapshot. Focus moves between panes with
`KeyBindings` (`tab` / `shift-tab`, and a `has_focus` filter per pane), movement
inside the focused pane with the arrow keys and `j`/`k` exactly as
`src/ui/run_board.py` already binds them, and `q` / `Ctrl-C` exits. Refresh is
the mechanism of ADR 0002 §3: one `asyncio` task from `pre_run`, `await
asyncio.sleep(refresh_interval)`, one read tick, `app.invalidate()`, repeat. The
render layer is unchanged in substance: `src/ui/run_board_data.py` keeps opening
one short-lived `mode=ro` connection per public call and degrading to
`[]`/`None` on failure.

### (b) A desktop GUI toolkit

A native window with three widgets, built on either the standard-library
`tkinter` (three `Text`/`Frame` widgets, `after()` as the timer) or a
third-party Qt binding (`PySide6`/`PyQt6`: dock or splitter widgets, `QTimer`,
key events on the widget tree). Both shapes share the same properties: a window
server is required, the toolkit owns a second event loop, and the toolkit is
either absent from the image (`libtk8.6.so` is missing, Qt is not installed) or
has to be added to `pyproject.toml`, `pdm.lock` and the container image.

## 2. Comparison

| Criterion | (a) `prompt_toolkit` terminal panes | (b) Desktop GUI toolkit | Winner |
|---|---|---|---|
| Keyboard-driven three-panel navigation | `KeyBindings` + `has_focus` filters give per-pane focus and per-pane bindings; `HSplit`/`VSplit` reflow on terminal resize via the toolkit's own SIGWINCH handling; the repo already binds `up`/`down`/`k`/`j`/`q`/`c-c` this way in `src/ui/run_board.py` | Fully capable (Qt is excellent at keyboard navigation), but every binding is toolkit-specific code in a stack the repo has never used, and focus policies differ between Tkinter and each Qt binding | (a) |
| Async refresh integration | Native: the `Application` runs **on** the asyncio loop, so the refresh task is `asyncio.sleep` + `app.invalidate()` in the same loop ADR 0002 §3 already mandates — no thread, no `call_soon_threadsafe`, no shutdown protocol | Two event loops to reconcile: Qt needs `qasync`/a `QTimer` bridging asyncio, or a worker thread that marshals updates back with signals — either way the "no thread, no second loop" property of ADR 0002 §3 is broken | (a) |
| Rendering latency | One frame per `invalidate()`; the renderer diffs against the previous screen and writes only changed cells to the terminal, with no IPC to a window server. A few hundred text rows repaint in well under the 1.0 s default tick | Also fast, but every repaint is a round trip through the display server and a compositor; the sub-frame difference is invisible at a 1 Hz refresh — the latency advantage is real and irrelevant | tie (irrelevant at 1 Hz) |
| Headless / SSH and display-server requirements | **Terminal only**: needs a PTY, nothing else. Works over SSH, in `docker exec -it`, in the provisioned container (`DISPLAY` unset) and in CI | **Requires a display server**: X11 or Wayland (Tk or Qt on Linux), plus, in practice, `Xvfb` for any automated run — neither `Xvfb` nor `xvfb-run` is in the image, and `DISPLAY`/`WAYLAND_DISPLAY` are unset in the container | (a) — decisive |
| Cross-platform support | Linux, macOS and Windows terminals (its own Win32 console backend on Windows); the only environmental requirement is "a terminal", which every host that can run the CLI already has | Also cross-platform, but each platform needs its own toolkit build and its own display server/native-stack expectation; a headless Linux host is unsupported | (a) |
| Testability | Proven here: `create_pipe_input()` + `create_app_session(input=pipe, output=DummyOutput())` + `pipe.send_text(...)` drives the real `Application` in-process with no display (see `tests/test_run_board_ui.py`); pane renderers stay pure functions over a snapshot and can be asserted as text | Requires `xvfb-run`/`QT_QPA_PLATFORM=offscreen` or a mocked window server; widget state is inspected through toolkit objects rather than rendered text, so the assertions are toolkit-coupled | (a) — decisive |
| Packaging and install footprint | **Zero new packages**: `prompt-toolkit>=3.0.53` is declared and locked (`wcwidth` is its only runtime dependency); pure Python, no C extension, no image change | Tkinter needs `_tkinter` plus the Tcl/Tk shared libraries (`libtk8.6.so` is missing from the image — an image rebuild, not a pip install); a Qt binding adds tens to hundreds of megabytes of Qt shared libraries to `pyproject.toml`, `pdm.lock` and the image, plus a platform-specific wheel matrix | (a) — decisive |
| Maintenance risk | One UI stack to track, already pinned and already exercised by the CLI and the run board; the version floor `prompt-toolkit>=3.0.53` is shared with them, so a bump is a single change the existing test suite checks | A **second** UI stack with its own release cadence and API breaks; Tkinter is present only when the interpreter is built against Tcl/Tk (it is not, here); Qt bindings add a licence obligation (`PySide6` is LGPLv3, `PyQt6` is GPLv3/commercial) and a per-platform packaging burden, for a console whose entire job is text | (a) |

The verdict is not a close call on the criteria that bind this project: display
server, packaging footprint, refresh-loop integration and headless testability
all point one way, and the one criterion a GUI toolkit might win on (raw
rendering latency) is worth nothing at a one-second refresh of text rows.

## 3. Host and display requirements

- **Display requirement: terminal only.** A terminal (or a PTY) is the entire
  requirement. No X11 server, no Wayland compositor, no Xvfb, no remote desktop,
  no GPU, no font installation beyond a monospace terminal font, and no specific
  terminal emulator.
- **Works over SSH and in containers.** The console runs in the operator's
  existing terminal session, including `ssh host`, `docker exec -it` and the
  provisioned `agentic-pdm` container, where `DISPLAY` and `WAYLAND_DISPLAY` are
  unset.
- **Host requirements are the ones the CLI already has:** the Python 3.14
  interpreter (`requires-python = "==3.14.*"`), the repository's declared
  dependency set, and read access to the registry database file. Nothing is
  added for the console.
- **No display-server probe, no graceful degrade to a window, no fallback
  branch.** Because the delivery technology needs no display, there is no
  "headless mode" to detect: the same code path runs on a laptop and in a
  container.
- **Colour and width:** colour is optional decoration the terminal may disable;
  the layout must degrade to a plain 80×24 terminal and reflow on resize, which
  `prompt_toolkit`'s own layout engine and resize handling provide.
- **Exit behaviour:** the console exits back to the operator's shell (exit `0`)
  on `q` / `Ctrl-C`; it never leaves the terminal in raw mode and never requires
  a terminal teardown step from the operator.

## 4. Packaging impact

- **New runtime dependency: none.** `pyproject.toml` was checked before this
  decision: `prompt-toolkit>=3.0.53` is **already** declared in
  `[project].dependencies`, so no declaration is added and no duplicate is
  created. `pdm.lock` already carries `prompt-toolkit` at `3.0.53` (group
  `default`, dependency `wcwidth>=0.1.4`), which satisfies the declared
  constraint.
- **`pyproject.toml` and `pdm.lock` are unchanged by this decision.** No
  `pdm add`, no `pdm lock` run, no version bump. The constraint the console must
  be built against is the one already recorded there:
  **`prompt-toolkit>=3.0.53`**. Downstream tasks must not tighten it, re-declare
  it, or add a second UI package.
- **Install footprint:** unchanged. `prompt_toolkit` is pure Python with a single
  runtime dependency (`wcwidth`); there is no C extension, no compiled wheel
  beyond the pure-Python one, and no system package.
- **Container image:** unchanged. No `libtk8.6`, no Qt shared libraries, no
  `Xvfb` — the missing pieces a GUI toolkit would have required the image to
  start carrying.
- **No console-script entry point is added.** `[project.scripts]` stays absent
  and `[tool.pdm] distribution = false` stays as it is; the console is reached
  through a module entrypoint wired into the existing CLI dispatch
  (`src/cli/cli.py`), exactly as the `run-board` subcommand already is. Adding
  an installed script would change the packaging story for the whole repository
  and is not needed to launch the console.
- **No new environment variable, config file, or host prerequisite** is
  introduced by the delivery technology.

## 5. The rejected alternative: a desktop GUI toolkit

**Chosen:** (a), the `prompt_toolkit` terminal multi-pane application.
**Rejected:** (b), a desktop GUI toolkit (Tkinter or a Qt binding), on these
grounds, in order of weight:

1. **It requires a display server, and the work runs where there is none.** The
   provisioned container has `DISPLAY` and `WAYLAND_DISPLAY` unset and no
   `Xvfb`/`xvfb-run`; CI and `ssh` sessions look the same. A console that cannot
   start on the host that runs the pipelines is not a console for this project.
2. **It adds a second UI stack and its packaging cost.** Tkinter is not usable
   here at all (`libtk8.6.so` is missing from the image, and this worktree's
   virtualenv cannot even import it), so the real GUI choice is a Qt binding:
   tens to hundreds of megabytes of Qt shared libraries in `pyproject.toml`,
   `pdm.lock` and the image, a per-platform wheel matrix, and a licence
   obligation (LGPLv3 for `PySide6`, GPLv3/commercial for `PyQt6`) — for a view
   whose content is text rows.
3. **It breaks the refresh model ADR 0002 §3 fixed.** `prompt_toolkit` runs on
   the asyncio loop, so the refresh is one `asyncio.sleep` task in the same loop.
   A GUI toolkit brings its own event loop, which means `qasync`, a `QTimer`
   bridge, or a worker thread; ADR 0002 §3 rejected a refresh thread on the
   record and a second event loop is worse.
4. **It is far harder to test here.** Headless `prompt_toolkit` testing is proven
   in this repo (`create_pipe_input` + `create_app_session` + `DummyOutput`);
   a GUI needs `xvfb-run` or an offscreen platform plugin that the image does not
   ship, and its assertions run through toolkit objects instead of rendered text.
5. **Its one real advantage is worthless at this cadence.** A GUI toolkit paints
   a smoother frame than a terminal. The console repaints one snapshot of text
   rows per second; the difference is unobservable, and it does not pay for any
   of the four costs above.
6. **Maintenance risk is strictly higher.** Today the repository has exactly one
   UI stack, pinned, exercised by the CLI and by the run board's tests. A GUI
   toolkit makes two stacks diverge, each with its own release cadence and
   platform support matrix, and leaves the second one untested on every host the
   project actually runs on.

## Alternatives summary

| Decision | Chosen | Rejected | Why the chosen option won |
|---|---|---|---|
| Delivery technology | terminal multi-pane application built on `prompt_toolkit` (one `Application`, `HSplit`/`VSplit` panes, `KeyBindings`, `pre_run` asyncio refresh task, in-process with the CLI) | desktop GUI toolkit — Tkinter (stdlib) or `PySide6`/`PyQt6` | needs a terminal and nothing else (works over SSH and in the display-less container); zero new dependencies (`prompt-toolkit>=3.0.53` already declared and locked); the asyncio refresh model of ADR 0002 §3 carries over unchanged; headless testing already proven in `tests/test_run_board_ui.py`; fits an 80×24 terminal and reflows on resize; faster to build, review and test |

## 6. Consequences for the console tasks

This decision binds the console feature's downstream tasks. Labels come from
the plan registry (`PlanStore.allocate_task_labels`), which continues the
plan-wide label sequence instead of restarting per feature, so the console's
downstream tasks are labelled `task-031` … `task-036`; `task-031` (the shell) and
`task-032` (the conversation panel) each depend directly on this task. (The
brief's internal `008`–`013` numbers are the feature's sequence numbers, **not**
registry labels: `008` is the three-panel shell (`task-031`), `009`–`011` the
three panels (`task-032`–`task-034`), `012` the refresh loop and non-live mode
(`task-035`), and `013` the entrypoint (`task-036`).) Grouped by the units of
work the brief names — the three-panel shell, the panels, the refresh loop and
the entrypoint — this decision fixes the following for each.

| Downstream task | What this decision fixes for it |
|---|---|
| `task-031` — Build three-panel application shell and navigation | The shell is **one `prompt_toolkit.Application`** with `full_screen=True`, whose layout is built from `prompt_toolkit.layout` containers (`HSplit` for the vertical split, `VSplit` or a second `HSplit` for the panes, `Window` + `FormattedTextControl` leaves). Pane focus is a `KeyBindings` concern (`tab`/`shift-tab` with `has_focus` filters), not widget state. It is constructed inside a session so the existing headless test pattern still applies, and it is never assembled from hand-rolled ANSI escape strings. |
| `task-032` — Implement conversation panel and shared slash-command dispatcher | The panel is a `prompt_toolkit` container rendering **from one snapshot object captured at the start of the tick** (ADR 0002 §3: a repaint never mixes rows from two reads). Its renderer stays a pure function over the snapshot, as `src/ui/run_board.py`'s `render_run_board` / `render_run_detail` already are, so it is asserted as text without a terminal. The shared slash-command dispatcher rides the `prompt_toolkit` stack the CLI already uses (`PromptSession` / `KeyBindings` in `src/cli/cli.py`) and introduces no second UI toolkit. The panel reads the registry only through `src/ui/run_board_data.py`; it never opens SQLite itself. |
| `task-033` — Implement roles panel and role drill-down | The same panel contract: a `prompt_toolkit` container rendered by a pure function over the tick's snapshot, so the role list and the drill-down are asserted as text in the headless `create_app_session` / `DummyOutput` test. Registry reads go through `src/ui/run_board_data.py` only — no panel opens SQLite itself — and the 0001 column names the registry really has still bind: no `runs.id`, no `runs.created_at`, no `run_events.id` / `payload` / `task_id`. |
| `task-034` — Implement instances panel and chronological run detail | The same panel contract once more: the instance list and the chronological run detail are `prompt_toolkit` containers rendered by pure functions from the single per-tick snapshot, so event ordering comes from that one read and never from a second read taken mid-paint. Registry access stays behind `src/ui/run_board_data.py`, no panel opens SQLite itself, and a degraded read renders as a plain text notice instead of through a private connection. |
| `task-035` — Wire configurable refresh and non-live mode into the console | Exactly the ADR 0002 §3 mechanism, unchanged: **one** `asyncio` task started from the `Application`'s `pre_run` callback, `await asyncio.sleep(refresh_interval)` then one read tick then `app.invalidate()`, repeating until the operator quits — no thread, no `time.sleep`, no `watchdog`/`inotify`, no second event loop (which is precisely what the GUI option would have forced). The configurable interval is that single `asyncio.sleep` interval; `DEFAULT_REFRESH_INTERVAL_S = 1.0` and `STALE_RUNNING_AFTER_S = 120.0` keep their 0002 meanings, each tick opens and closes its own short-lived `mode=ro` connection, and a `SQLITE_BUSY` read keeps the last rendered snapshot on screen. The non-live `--once` mode is the same render path — one snapshot, one paint, exit — with the refresh task simply not started. |
| `task-036` — Add documented entrypoint and preserve compatibility paths | The console is reached through a **module entrypoint wired into the existing CLI dispatch** (`src/cli/cli.py`), in-process, exactly as the `run-board` subcommand is; **no `[project.scripts]` console script is added**, so `[tool.pdm] distribution = false` and the packaging story stay as they are. Invocation requires a terminal and nothing else, and a clean quit exits `0`. The preserved compatibility paths (`src/main.py`, `src/ui/run_board.py`) stay on the one pinned `prompt_toolkit` stack, and the added import-boundary test keeps the console modules free of execution-layer imports. |

## Consequences

- The console ships on a technology the repository already depends on, already
  packages, already tests headlessly and already uses for the CLI and the run
  board. Nothing is installed to get it, and no image changes.
- **No new runtime dependency, no `pyproject.toml` change and no `pdm.lock`
  change** follow from this decision: `prompt-toolkit>=3.0.53` was already
  declared and is already locked at `3.0.53`. That constraint is the recorded
  contract for downstream tasks; none of them may add a second UI package.
- The console runs wherever the CLI runs: over SSH, inside `docker exec -it`,
  in the display-less provisioned container and in CI. There is no headless
  branch and no display-server probe to keep working.
- Because the chosen technology runs on asyncio, the refresh model ADR 0002 §3
  fixed (one `pre_run` background task, `asyncio.sleep` + `app.invalidate()`, no
  thread, no watcher) carries over verbatim to the three-pane shell instead of
  being re-litigated — and the same short-lived `mode=ro` read path
  (`src/ui/run_board_data.py`) keeps the observer unable to write.
- Headless testing stays cheap: the `create_pipe_input` / `create_app_session` /
  `DummyOutput` pattern already used in `tests/test_run_board_ui.py` extends to a
  multi-pane `Application`, so pane focus, panel content and quit behaviour are
  all assertable without a display.
- The recorded limitation: the console's visual vocabulary is text in a terminal.
  No mouse, no images, no smooth animation, and a minimum terminal size below
  which panels must degrade rather than scroll. That is the accepted price of a
  console that runs everywhere the pipelines run; any future request for a
  graphical front end is a **separate decision** and must not be smuggled into
  these tasks.
- Out of scope for this task: no console shell, panel, widget, refresh loop, run
  registry reader, event instrumentation or slash-command code — nothing under
  `src/` is created or modified — and no change to `pyproject.toml` or
  `pdm.lock` (the selected package was already declared and locked); this task
  delivers only this decision record and the documentation check that guards it.
