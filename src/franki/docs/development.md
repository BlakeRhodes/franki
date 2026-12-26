# Development

Run commands from the project root. Install [uv and Python](install.md) and a recent Node.js for the JavaScript tests. The browser receives plain HTML, CSS and JavaScript without a frontend build.

## Source map

| Location | Purpose |
| --- | --- |
| `firmware/atom-echo/` | PlatformIO project and ESP32 firmware |
| `src/franki/receiver.py` | Separate device and local administration listeners |
| `firmware/atom-echo/src/CaptureButton.h`, `src/franki/listening.py` and `transcription.py` | Button gestures, endpoint detection and local transcription |
| `src/franki/admin.py` | Sign-in, session validation and browser voice tickets |
| `src/franki/browser_voice.py`, `static/microphone.js` and `static/talk.js` | Browser audio capture, Talk controls and playback |
| `src/franki/static/` | Host interface and documentation styles |
| `src/franki/docs/` | Markdown guides bundled in the Python package |
| `src/franki/documentation.py` | Guide navigation, allowed pages and HTML rendering |
| `src/franki/docs_mcp.py` | Read-only search and retrieval for spoken questions |
| `src/franki/conversation.py` and `memory.py` | Topic selection, SQLite storage, permissions and forgetting |
| `src/franki/retrieval.py` and `memory_mcp.py` | LangChain message window, archive search and memory tools |
| `src/franki/mcp_tools.py` and `responses.py` | MCP discovery, LangChain tool calls and provider adapters |
| `src/franki/agent.py` and `jobs.py` | LangGraph execution, plan updates, verification, voice task controls and restart checkpoints |
| `src/franki/working.py`, `grumbles/` and `speech.py` | Local cues, Piper speech and acknowledged browser and Echo playback |
| `src/franki/policy.py` and `confirmation.py` | Tool permissions, spoken decisions and checks before approved actions |
| `src/franki/computer_mcp.py`, `shell.py` and `executor.py` | Shell tool, confirmation checks and direct host execution |
| `src/franki/web_mcp.py`, `web_sources.py`, `web_settings.py` and `web_http.py` | [Web research](web.md), adapters, grants and bounded public requests |
| `containers/searxng/` | Optional local search service and upstream engine settings |
| `tests/` | Python integration tests and JavaScript tests |

Use relative Markdown links between guides. Register each new guide in `GUIDES` and link it from the index. Keep guides under 16 KiB each and use level-two headings to separate searchable sections. The local reader renders the Markdown with raw HTML disabled. Guides are available before sign-in and may be sent to the reply provider. Keep credentials, private examples and machine-specific output out of these files.

## Audio capture protocol

Protocol 2 devices advertise `tap_to_talk` in `hello`. The receiver acknowledges it in `ready`. The Echo sends `tap` for a short release, including one that happened while waiting for `ready`. Only tapped recordings use `listening.py`. It runs faster-whisper’s local Silero speech detector on a rolling four-second window, measuring quiet in audio samples. A `finish` message asks the Echo to stop. The receiver accepts frames already in flight and saves the recording only after the normal `end` message. A second press or the 29-second device deadline can end capture independently. A C++ compiler lets pytest exercise the firmware’s button logic on the host.

The signed-in browser uses the same protocol over the loopback administration listener. A CSRF-protected request issues a single-use, 10-second WebSocket ticket. The browser sends it as an offered subprotocol. Only the public protocol name is selected. `static/microphone.js` produces PCM16 frames and `static/talk.js` schedules playback and acknowledges completion. `browser_voice.py` returns display text and runs local drafts on the transcription executor. Drafts bypass the response queue. Browser and Echo turn timing objects select separate speakers while sharing the same job manager and confirmation checks.

## Memory and tool flow

SQLite remains the source of truth for [memory](memory.md). The router sees two short exchanges from the active topic. Franki merges the last 30 minutes of eligible exchanges with older pairs from the selected topic. LangChain Core estimates the rolling token count and trims complete pairs to fit smaller provider windows. A `BaseRetriever` runs full-text searches on a separate read-only connection through `ainvoke`. SQLite FTS5 ranks keyword and phrase matches. Automatic retrieval excludes the current recording, incomplete turns and IDs already in history. Up to four `Document` excerpts accompany the current user request as untrusted data. This requires no embedding service, additional model request or second archive.

The OpenAI Responses and Ollama adapters keep their native protocols. Each turn exposes permitted MCP tools as LangChain `BaseTool` instances. A `ToolCall` goes through Franki’s policy, budget, [spoken confirmation](security.md) and audit checks. A `ToolMessage` carries the result back with the corresponding call ID. Successful tool names and verified changes to shell targets can be stored in the exchange’s `activity` column. These summaries stay out of the full-text index and diagnostic lines. Franki disables LangSmith tracing for retrieval and tool invocation to keep private data local.

Both providers use one LangGraph `StateGraph`. It requests a model step, dispatches each tool, observes results and checks outstanding work before speaking. The `write_todos` tool from LangChain’s `TodoListMiddleware` tracks complex requests. Streamed graph updates feed the debug log. The [interrupt](https://docs.langchain.com/oss/python/langgraph/interrupts) node only waits for a decision. Franki validates and executes the approved call once outside that node, then resumes with its result. The model receives no authority to approve a call. The in-memory graph checkpoint holds progress counters and flags. Active provider exchanges stay in memory. Tracing is disabled during graph execution.

The in-memory graph uses `durability="exit"` and LangGraph `RemainingSteps`. The safety ceiling is twice the maximum model requests plus three times the maximum tool attempts plus eight steps (1,032 by default). Graph headroom can reset on an interrupt. The shared `TaskBudget` in `resources.py` spans routing, the graph, MCP sessions and approval recordings. The provider adapters aggregate reported usage with LangChain Core `UsageMetadata` and `add_usage`. Timing metadata keeps totals independently of the last 512 events.

`ProgressTracker` compares action signatures and in-memory result fingerprints. Web retrieval times are ignored. Three identical failures or unchanged results prompt a different approach. Four model rounds without evidence trigger recovery guidance. Two more lead to a tool-disabled summary. New evidence clears the stall. Extensions require recent progress in the last four rounds and fresh evidence for each increase of a resource.

The authenticated `/response-settings` endpoint returns `task_limits` with the other response settings. POST accepts an object of overrides alongside the model and character fields. Omitted limits keep their saved values. See [defaults](providers.md).

`TaskManager` separates foreground exchanges from up to two background tasks. It saves a compact checkpoint in `tasks.sqlite3` and serializes changes to matching known paths. After a restart, a spoken resume starts a new graph with the original request and saved observations. A command with an uncertain outcome blocks recovery. Progress announcements return to the originating device when its speaker and microphone are idle. Capture, foreground replies and approval prompts have priority.

`ToolPolicy.authorize` combines a model’s optional `destructive` flag with local checks. Tree-sitter parses Bash syntax to identify common changes and literal targets for confirmation and history. A model can request more scrutiny but cannot grant approval. For confirmed actions Franki checks the original command, shell, working directory and observed targets again before launch. The executor passes the original text to the account’s shell via `asyncio.create_subprocess_exec`. Programs inherit the receiver’s privileges and environment regardless of the syntax recognized. When command results must stay local, the voice handler reports approved actions directly and `LocalReply` ends the model loop for routine commands.

## Run checks

```sh
uv sync --locked --group firmware
uv run --no-sync pytest -q
uv run --no-sync ruff check src tests scripts firmware/atom-echo/trust.py
node tests/test_ui.mjs
scripts/check-security.sh
```

The security script audits locked dependencies and checks the pinned speech assets. It needs network access for advisories and missing downloads. Use [the firmware build](firmware.md) to verify compilation separately. The upload command replaces device firmware.

Tests use simulated devices and providers. For a browser check, [start the host](install.md), sign in and test **Talk** with tap, hold and **Cancel**. Confirm that only the two sent recordings appear in **Debug log**. Check playback in the original tab and verify that closing it releases voice for a new tab.

To check an Echo, tap and release, wait for red, ask a short question and let the pause end the recording. Check the transcript and listen to the reply. Repeat with a second tap to send early, then with a long hold and release. Check the [stop reasons](troubleshooting.md) for both tapped recordings. Test [working sound interruption](firmware.md), reconnect the Echo and repeat a question.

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
