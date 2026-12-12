# Tests DOX

## Purpose

- Own the pytest suite, fixtures, fake widgets/clients, and local regression coverage.

## Ownership

- All files under `tests/` are owned here, including self-signed certificate fixtures.
- Tests may import package sources and package backend `src/` directories directly when validating local package contracts.
- `test_computer_use_contract.py` checks macOS and Windows backend imports and boolean payload behavior in fresh interpreters, both with the current CLI and with `agent_zero_cli.text_utils` unavailable as in older releases.
- `test_computer_use.py` and `test_wayland_backend_package.py` cover system/CLI Python isolation, standalone helper import precedence, bounded startup stderr, unavailable native dependencies, and probe timeouts without requiring desktop libraries or portal approval.
- `test_plugin_backend.py` exercises Core's Host Computer Use skill handler through the shared `ComputerUseManager` with fake platform helpers: chat isolation/reuse, no input before startup, existing silent approval, screenshot delivery, and bounded failures without permission retries.
- `test_composer_controls.py` covers generic optional controls, two unrelated descriptors, older Core, stale host/chat/revision work, CSRF/base paths, and anchored choice popovers using fake clients and Textual pilots. Fixtures must not depend on any particular optional plugin.
- `test_chat_log.py` covers layout-supplied rendering widths, resize/border integrity, repaint-only status animation with cached details, and coalesced bottom-follow callbacks. Assert work counts and lifecycle behavior rather than machine-dependent timing thresholds.

## Local Contracts

- Async tests use pytest/anyio with asyncio-compatible fixtures; many files set `pytestmark = pytest.mark.anyio`.
- Prefer `tmp_path`, `monkeypatch`, and local fake classes over real user config or live services.
- Installer tests isolate the executable search path and uv bin directory to exercise both owners of the optional `a0` shorthand.
- Remote-tree coverage checks environment/`.env` precedence, inheritance, zero and malformed values, both frontend publishers, live acknowledgement changes, older-Core fallback, and host overrides. Core policy stubs include both `resolve_tool` and `ensure_tool_allowed`; Browser config expectations include its idle timeout.
- `tests/test_app.py` fake widgets mirror the widget API used by `AgentZeroCLI`. When app code calls a new widget method, update the fake.
- Connection-header coverage checks initial host selection and manual entry stay quiet, while connection attempts, errors, and connected chats restore the status row.
- Splash layout tests load the real stylesheet and echo host-state messages like the app. Check complete rendered button labels, heading/Refresh alignment and spacing, the bottom manual-URL toggle, absence of splash workspace paths, visible connection controls at compact sizes, stable selection/focus, and manual-input preservation across resize.
- `test_banner.py` checks the shared splash/chat logo at width boundaries and through resize, including full lettering in short wide windows and the symbol-only fallback in narrow ones.
- Chat-tab regression coverage clicks `+` and returns to the original tab using real widgets, checking one banner per transcript with both live and replayed greetings.
- `test_chat_list.py` covers repeated F6 during loading/selection, immediate dismissal before a slow chat switch, mouse/keyboard selection, cancellation, and long-list navigation without per-chat widget trees.
- Chat search coverage retains literal highlighted snippets, local title hits, candidate scope/order, keyboard focus/selection, pending-result guards, stale cancellation, empty/error recovery, and short-terminal bounds. `test_client.py` checks the query request and older/malformed Core replies; Core owns search validation and matching tests.
- Image-rendering tests use `ImageRenderer.for_test()` or a fake renderer; they must not probe a developer terminal, import native terminal backends for headless/gateway tests, or require a live Agent Zero image endpoint.
- Connector/plugin tests should not require a live Agent Zero server unless a test is explicitly designed as live/integration coverage.
- Instance-discovery scenarios must stub every competing runtime path they do not exercise, including Docker CLI, local sockets, HTTP APIs, and WSL, so a developer's running containers cannot change expected results.
- `tests/test_plugin_backend.py` may resolve a plugin root from `A0_CONNECTOR_PLUGIN_ROOT`, a local `plugin/`, or a sibling Agent Zero checkout. Keep fake Agent Zero helper modules isolated and reset between tests.
- Host file and shell transport tests use Core's `HostTextEditor` and `HostExecution`. Core tests the agent-facing input normalization, destination selection, and saved tool permissions.
- `test_remote_exec.py` checks real POSIX shell status, input, interruption, late polls and restart. Feed split bytes to the reader to check UTF-8 and marker boundaries deterministically.
- Its `helpers.tool` stub includes Core's boolean argument parsing, preserving caller defaults for missing or unrecognized values.
- Certificate fixtures are test assets only; do not replace them with real secrets.
- Transcript image widget tests use fake renderers backed by ordinary Textual widgets; focused tests must not instantiate native terminal-image controls or emit terminal graphics sequences.

## Work Guidance

- Add focused regression tests near the behavior changed.
- Gateway recovery tests exercise an Instance outage beyond the initial retry window with Computer Use enabled, and distinguish temporary transport failures from access and protocol errors.
- Preview tests must assert forced half-cell mode and usable explicit widget construction, while native TGP/Sixel visual acceptance remains a separately recorded capable-terminal check.
- Keep test names behavior-oriented.
- Mark tests for platform-only modules so a full suite on another supported OS skips them before importing unavailable platform internals.
- Avoid sleeps and timing assumptions unless there is no better signal.
- Use full suite verification for shared protocol, backend contract, or UI orchestration changes.
- Gateway coverage must include its parser/JSONL contract, tools-only connection without chat creation, authentication and capability failures, no-context reconnect, all four tool families, five permission scopes, scope dependencies, result-before-metadata ordering, correlated command success/failure, and complete shutdown cleanup. macOS Computer Use coverage must assert staged Accessibility then Screen Recording setup, one prompt per service, fresh helper polling, bounded timeout, and resumption of the original start request. macOS A0 Tag coverage must separately prove that its private session still requires Accessibility but can return text-only context without Screen Recording, while verified native-window screenshots remain fail-closed.
- Windows A0 Tag coverage must exercise both HWND-backed native Edit ranges and HWND-less UIA TextPattern fields, protected-field ordering, exact Unicode value/range/caret revalidation, normalization rollback, target lifecycle, failed-context target disposal, stdio privacy, and refusal to replace failed active-window crops with desktop screenshots. Windows ordinary input coverage must prove that printable text, including pywinauto metacharacters and Unicode surrogate pairs, remains literal while explicit key chords keep their native virtual-key mapping.
- Large-payload boundary, binary, cancellation, and reconnect regressions belong in the default suite. The 16/32/64 MiB transport soak is marked `large_payload_soak` and remains skipped unless `A0_RUN_LARGE_PAYLOAD_SOAK=1`; this keeps ordinary CI fast while exposing one deterministic nightly command.

## Verification

- The autouse preference fixture redirects the CLI settings and remembered sessions into each test’s temporary directory.
- Native host Chromium integration uses a disposable profile. Set `A0_TEST_CHROMIUM` to an installed headed Chromium-family executable and run `./.venv/bin/python -m pytest tests/test_host_browser.py tests/test_host_browser_keyboard.py -k native_chromium`.
- The native profile-and-attach test covers raw browser and tab commands, console events, nested sessions, rejection of another chat's session IDs, and cleanup alongside the ordinary page helpers.
- `test_host_browser_history.py` uses the same executable in headless mode. Its loopback server holds a parser-blocking response until the test releases it, including for a cross-site iframe.
- Full suite: `./.venv/bin/python -m pytest tests/ -v`.
- Async fallback: `./.venv/bin/python -m pytest tests/ -v -p anyio --anyio-backends=asyncio`.
- Large-payload soak: `A0_RUN_LARGE_PAYLOAD_SOAK=1 ./.venv/bin/python -m pytest tests/test_client.py -m large_payload_soak -v`.

## Child DOX Index

No child DOX files.
