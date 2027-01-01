# Development

Run commands from the project root. Install [uv and Python](install.md) and a recent Node.js for the JavaScript tests. The browser receives plain HTML, CSS and JavaScript without a frontend build.

## Source map

| Location | Purpose |
| --- | --- |
| `firmware/atom-echo/` | PlatformIO project and ESP32 firmware |
| `src/franki/capabilities.py`, `tool_selection.py` | Tool catalog and tool discovery |
| `src/franki/receiver.py` and `wireguard.py` | Echo, desktop and optional single-peer HTTPS listeners |
| `src/franki/settings.py` and `settings_mcp.py` | Shared settings validation, configuration lookup, proposals and saves |
| `firmware/atom-echo/src/CaptureButton.h`, `src/franki/listening.py` and `transcription.py` | Button gestures, endpoint detection and local transcription |
| `src/franki/admin.py` | Sign-in, session validation and WebSocket tickets for Chat and Talk |
| `src/franki/browser_chat.py` and `static/chat.js` | Text messages, saved chat sidebar and approvals |
| `src/franki/browser_voice.py`, `static/microphone.js` and `static/talk.js` | Browser audio capture, Talk controls and playback |
| `src/franki/static/` | Host interface and documentation styles |
| `src/franki/docs/` | Markdown documentation in the Python package |
| `src/franki/documentation.py` | Documentation navigation, allowed pages and HTML rendering |
| `src/franki/utilities_mcp.py` | In-process calculator, unit conversion, dates, statistics and text comparison |
| `src/franki/docs_mcp.py` | Read-only search and retrieval for chat and voice questions |
| `src/franki/conversation.py` and `memory.py` | Voice sessions, chat context, SQLite storage, permissions and forgetting |
| `src/franki/retrieval.py` and `memory_mcp.py` | Message window, keyword and vector search, and memory tools |
| `src/franki/builtin_mcp.py` | MCP v2 server registration, schema validation and result formatting for built-in tools |
| `src/franki/mcp_tools.py` and `responses.py` | MCP discovery, LangChain tool calls and provider adapters |
| `src/franki/orchestration.py` | Conversation tasks and tool evidence |
| `src/franki/mcp_edits.py` | Section interviews and optional readback after an external tool succeeds |
| `src/franki/agent.py` and `turns.py` | Provider loop, verification, approval continuation and interruption |
| `src/franki/working.py`, `grumbles/` and `speech.py` | Local cues, Piper speech and acknowledged browser and Echo playback |
| `src/franki/policy.py` and `confirmation.py` | Tool permissions, chat and voice decisions and checks before approved actions |
| `src/franki/computer_mcp.py`, `shell.py`, `executor.py` and `verification.py` | Shell tool, approval, direct execution and bounded checks of file changes |
| `tests/` | Python integration tests and JavaScript tests |

Use relative Markdown links within the documentation. Register new pages in `GUIDES` and link them from the index. Keep pages under 16 KiB each and use level-two headings for search. Raw HTML is disabled. The documentation is public and may be sent to the reply provider. Keep credentials and private examples out of it.

## Text message protocol

A signed-in tab requests a single-use ticket with `POST /chat-ticket` and opens `/chat` with the `franki-chat` WebSocket protocol. Chat and Talk tickets are scoped to their own paths. A text message enters the response queue through a private `chat-*.json` input. The host creates no WAV, skips speech and never replays chat on startup. **Stop** closes the chat socket.

A new socket starts fresh unless the tab supplies a `conversation_id`. The socket remembers the conversation and the tab includes the ID on follow-ups so reconnects keep their context. **New chat** sets `new_chat` on the next message. **Saved chats** uses `POST /memory/chat` to list eligible conversations or fetch one transcript by ID. The host checks sharing permissions and expiration again on send. A pending approval expects a boolean decision and the matching request ID on the original socket. Ordinary text cannot approve the action.

## Audio capture protocol

Protocol 2 devices advertise `tap_to_talk` in `hello`. The receiver acknowledges it in `ready`. The Echo sends `tap` for a short release, including one that happened while waiting for `ready`. Only tapped recordings use `listening.py`. It runs faster-whisper’s local Silero speech detector on a rolling four-second window, measuring quiet in audio samples. A `finish` message asks the Echo to stop. The receiver accepts frames already in flight and saves the recording only after the normal `end` message. The host sends `max_seconds` in `ready` for Talk and tap-capable devices. Both clients stop at the sample or clock limit and send `end`. The host checks the same sample limit and allows five seconds of transport delay. A second press can end capture early. Updated clients keep the old 29-second limit with older hosts. A C++ compiler lets pytest exercise the firmware’s button logic on the host.

The signed-in browser uses the same protocol over loopback or [WireGuard HTTPS](install.md). A CSRF-protected request issues a single-use, 10-second WebSocket ticket. The browser sends it as an offered subprotocol. Only the public protocol name is selected. `static/microphone.js` produces PCM16 frames and `static/talk.js` schedules playback and acknowledges completion. `browser_voice.py` returns display text and runs local drafts on the transcription executor. Drafts use up to the latest 30 seconds of audio and bypass the response queue. Final transcription uses the entire recording. Browser and Echo turn timing objects select separate speakers while sharing the same voice controls and confirmation checks.

## Memory and tool flow

The five built-in servers use the MCP v2 SDK in process. Each handler receives validated arguments and any approval state from the request metadata. External servers use Streamable HTTP with a dedicated `httpx2` client. Franki calls the session directly for each external operation so a schema mismatch cannot trigger an automatic second attempt.

SQLite stores [conversations and knowledge](memory.md). The single `voice_session` row points to the last voice conversation and records its most recent user input. Talk and Echo reuse it only while it is eligible and less than 30 minutes old. Typed tabs select their own IDs. Conversation expiration uses `last_active`, which includes replies. Only the current conversation supplies working history. The provider budget trims complete pairs. Automatic recall searches eligible durable knowledge. For earlier discussions the reply model can call `search_memory` and `read_memory`. SQLite FTS5 and normalized NumPy cosine rankings are combined by reciprocal rank fusion. The embedding provider is optional.

The receiver runs resumable maintenance when idle. It records pending work in SQLite and checks that the job and permissions remain valid before publishing derived records. Knowledge links to evidence in exchanges. Replacing a search document invalidates its vectors. Keep the embedding identity and historical authorization separate from the reply provider.

The OpenAI Responses and Ollama adapters keep their native protocols. Each turn exposes permitted MCP tools as LangChain `BaseTool` instances. A `ToolCall` goes through franki’s policy, [confirmation](security.md) and audit checks. A `ToolMessage` carries the result back with the corresponding call ID. Successful tool names and verified changes to shell targets can be stored in the exchange’s `activity` column. These summaries stay out of the full-text index and diagnostic lines. franki disables LangSmith tracing for retrieval and tool invocation to keep private data local.

Both providers use the same interruptible conversation loop. Each model response can request tools. franki returns their results together and checks outstanding shell writes before replying. A pending approval keeps the original request and unprocessed calls in memory. franki rechecks and runs the approved call once outside the model loop. Approved settings changes and verified external edits end the turn with a local reply.

A new recording can supersede a voice request. The host rejects a chat message during a voice request and blocks recording during a chat request. An already dispatched command can finish under its path locks. Explicit [background tasks](memory.md#background-tasks) use a separate queue. Each attempt appends diagnostic events to a private JSON Lines file without an event count limit. The first line identifies the attempt so a late playback cannot add events to a retry. The debug log also reads older inline events. Live timers come from the running host and disappear when a call finishes. Usage metadata measures model and tool activity independently of the event history.

`ToolPolicy.authorize` combines a model’s optional `destructive` flag with local checks. Tree-sitter parses Bash syntax to identify common changes and literal targets for confirmation and history. A model can request more scrutiny but cannot grant approval. For confirmed actions franki checks the original command, shell, working directory and observed targets again before launch. The executor passes the original text to the account’s shell via `asyncio.create_subprocess_exec`. Programs inherit the receiver’s privileges and environment regardless of the syntax recognized. When command results must stay local, the confirmation handler reports approved actions directly and `LocalReply` ends the model loop for routine commands.

A computer result includes `verification.status` (`verified`, `failed`, `incomplete` or `not_required`) and per-target checks. A model can propose extra checks such as `"verification": [{"path":"report.csv","csv_headers":["name","units"],"csv_row_count":2}]`. Only command targets and declared script outputs are eligible. A verified check covers that requirement alone. The agent keeps pending requirements through approvals and context trimming.

## Settings MCP

`settings__update` and `settings__reset` preview a change on a `SettingsDraft` using the same validation as the browser. Switching reply providers requires a different, compatible model in the same save. The host checks the current user message before saving [everyday preferences](settings.md) without approval. For approvals it compares the proposed values and settings revision again before writing. It reads back the saved fields and reports per-group revisions to the browser so it can refresh without overwriting drafts.

## Run checks

```sh
uv sync --locked --group firmware
uv run --no-sync pytest -q
uv run --no-sync ruff check src tests scripts firmware/atom-echo/trust.py
node tests/test_ui.mjs
scripts/check-security.sh
```

Tests use disposable databases and simulated devices and providers. For live checks, [start the host](install.md) with `uv run --no-sync franki`, sign in and choose a working model.

The security script audits locked dependencies and checks the pinned speech assets. It needs network access for advisories and missing downloads. Use [the firmware build](firmware.md) to verify compilation separately. The upload command replaces device firmware.

- **Chat** — Send a multiline message and follow-up. Test **Stop** and **New chat**. With memory sharing on, hide and reopen **Saved chats** at desktop and phone widths. Resume the thread and check the transcript.
- **Settings** — Ask for the recording limit and compare it with the browser. Request a provider switch with a different model, check the proposal, cancel and verify the original pair.
- **Talk** — Test tap, hold and **Cancel**. Verify playback in the original tab. Type in Chat between two voice requests. Compare voice IDs in **Debug log → Context**, then say “Start a new conversation” and check for a new ID.
- **Echo** — Wait for red after tapping. Ask a question and pause. Repeat with a second tap to send early, then hold and release. Check [stop reasons](troubleshooting.md), test [grumble interruption](firmware.md) and reconnect.

## Keep local data out of Git

Keep `uv.lock`, `.python-version` and the firmware project files including `platformio.ini`, `sdkconfig.defaults`, `partitions.csv` and `dependencies.lock` in source control. The generated environment, build products, model files and PlatformIO cache stay local.

Keep the entire `.local/` directory private. Use the default directory or place a custom data directory and standalone memory database outside the checkout. Store backups and exports outside the checkout too. Ignoring common filenames cannot prevent a renamed copy or a pasted transcript from being committed.

Review the file list and staged diff in a private terminal before committing.

```sh
git status --short --untracked-files=all
git diff --cached
```

If a secret was exposed, revoke it with its issuer. Removing a file from a later commit leaves earlier history intact. See [security](security.md).

## Implementation references

- [WiFiManager portal](https://github.com/tzapu/WiFiManager) and [Arduino WebSockets](https://github.com/Links2004/arduinoWebSockets)
- [faster-whisper](https://github.com/SYSTRAN/faster-whisper) and [pinned Whisper model](https://huggingface.co/Systran/faster-whisper-small.en/tree/d1d751a5f8271d482d14ca55d9e2deeebbae577f)
- [Piper Python API](https://github.com/OHF-Voice/piper1-gpl/blob/main/docs/API_PYTHON.md) and [Lessac voice model card](https://huggingface.co/rhasspy/piper-voices/blob/main/en/en_US/lessac/medium/MODEL_CARD)
- [OpenAI function calling](https://developers.openai.com/api/docs/guides/function-calling), [Ollama chat](https://docs.ollama.com/api/chat) and [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)
- [LangChain history trimming](https://reference.langchain.com/python/langchain-core/messages/utils/trim_messages), [retrievers](https://reference.langchain.com/python/langchain-core/retrievers/BaseRetriever) and [tools](https://docs.langchain.com/oss/python/langchain/tools)

## Comparing experimental capabilities

Open **franki configuration → Feature flags**. Each switch starts off. Save to change how new requests run. **Disable all experimental features** saves the original routing immediately. You do not need to restart franki. A request waiting for approval keeps its original routing. The usual permission and privacy checks still apply.

- **Combine memory search and retrieval** lets one tool search by keyword or fetch an exact entry. Forgetting still requires confirmation.
- **Show all primary capabilities to franki** gives the model the full permitted catalog, including external MCP tools, on each request. Enable combined memory search first.

To compare a switch, use the same question and model with it off and on. Check the debug log for the operations franki actually used. Previous conversations may influence the result. To compare independent requests, temporarily turn off memory sharing under **Provider privacy**, then restore your setting. Keep it enabled for memory tests. Use disposable notes for change tests.


### Testing external edits

Use a disposable MCP resource. Set its tool to **Confirm** and try a submission in Chat and Talk without a prior read. Approve once and verify the next request still prompts. Choose **Always allow**, complete the call and verify that the next request skips the local prompt after a restart. Check that the server receives the original arguments. Have the server return an `input_required` approval form. Check that only an approved response resumes the request with the original arguments and opaque request state.

Task progress lives in the response worker, keyed by conversation. The live turn owns fresh reads and carries them through the original approval. The dispatcher records operations and outcomes. When a prior read matches a completed replacement, franki can repeat the lookup to verify the result.

The tests in `tests/test_orchestration.py` and `tests/test_mcp_edits.py` use simulated providers and MCP servers. Keep the behavior independent of server names. A tool’s read-only hint never grants access. Approval and verification must use the original integration, schema and allowed operation. Keep content and raw error details out of diagnostic events.
