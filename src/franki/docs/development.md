# Development

Run commands from the project root. Install [uv and Python](install.md) and a recent Node.js for the JavaScript tests. The browser receives plain HTML, CSS and JavaScript without a frontend build.

## Source map

| Location | Purpose |
| --- | --- |
| `firmware/atom-echo/` | PlatformIO project and ESP32 firmware |
| `src/franki/capabilities.py`, `tool_selection.py` | Supervisor catalog, domain specialists and tool discovery |
| `src/franki/receiver.py` | Separate device and local administration listeners |
| `firmware/atom-echo/src/CaptureButton.h`, `src/franki/listening.py` and `transcription.py` | Button gestures, endpoint detection and local transcription |
| `src/franki/admin.py` | Sign-in, session validation and browser voice tickets |
| `src/franki/browser_voice.py`, `static/microphone.js` and `static/talk.js` | Browser audio capture, Talk controls and playback |
| `src/franki/static/` | Host interface and documentation styles |
| `src/franki/docs/` | Markdown documentation in the Python package |
| `src/franki/documentation.py` | Documentation navigation, allowed pages and HTML rendering |
| `src/franki/utilities_mcp.py` | In-process calculator, unit conversion, dates, statistics and text comparison |
| `src/franki/docs_mcp.py` | Read-only search and retrieval for spoken questions |
| `src/franki/conversation.py` and `memory.py` | Conversation discovery, isolated context, SQLite storage, permissions and forgetting |
| `src/franki/retrieval.py` and `memory_mcp.py` | Message window, keyword and vector search, and memory tools |
| `src/franki/mcp_tools.py` and `responses.py` | MCP discovery, LangChain tool calls and provider adapters |
| `src/franki/agent.py` and `turns.py` | Provider loop, verification, spoken approval continuation and interruption |
| `src/franki/working.py`, `grumbles/` and `speech.py` | Local cues, Piper speech and acknowledged browser and Echo playback |
| `src/franki/policy.py` and `confirmation.py` | Tool permissions, spoken decisions and checks before approved actions |
| `src/franki/computer_mcp.py`, `shell.py` and `executor.py` | Shell tool, confirmation checks and direct host execution |
| `tests/` | Python integration tests and JavaScript tests |

Use relative Markdown links within the documentation. Register new pages in `GUIDES` and link them from the index. Keep pages under 16 KiB each and use level-two headings for search. Raw HTML is disabled. The documentation is public and may be sent to the reply provider. Keep credentials and private examples out of it.

## Audio capture protocol

Protocol 2 devices advertise `tap_to_talk` in `hello`. The receiver acknowledges it in `ready`. The Echo sends `tap` for a short release, including one that happened while waiting for `ready`. Only tapped recordings use `listening.py`. It runs faster-whisper’s local Silero speech detector on a rolling four-second window, measuring quiet in audio samples. A `finish` message asks the Echo to stop. The receiver accepts frames already in flight and saves the recording only after the normal `end` message. A second press or the 29-second device deadline can end capture independently. A C++ compiler lets pytest exercise the firmware’s button logic on the host.

The signed-in browser uses the same protocol over the loopback administration listener. A CSRF-protected request issues a single-use, 10-second WebSocket ticket. The browser sends it as an offered subprotocol. Only the public protocol name is selected. `static/microphone.js` produces PCM16 frames and `static/talk.js` schedules playback and acknowledges completion. `browser_voice.py` returns display text and runs local drafts on the transcription executor. Drafts bypass the response queue. Browser and Echo turn timing objects select separate speakers while sharing the same voice controls and confirmation checks.

## Memory and tool flow

SQLite stores [conversations and knowledge](memory.md). The router sees the active conversation and up to five alternatives, each with recent exchanges and available summaries. Only the chosen conversation supplies working history. The provider budget trims complete pairs. Automatic recall combines eligible durable knowledge with archived material. SQLite FTS5 and normalized NumPy cosine rankings are combined by reciprocal rank fusion. The embedding provider is optional.

The receiver runs resumable maintenance when idle. It records pending work in SQLite and checks that the job and permissions remain valid before publishing derived records. Knowledge links to evidence in exchanges. Replacing a search document invalidates its vectors. Keep the embedding identity and historical authorization separate from the reply provider.

The OpenAI Responses and Ollama adapters keep their native protocols. Each turn exposes permitted MCP tools as LangChain `BaseTool` instances. A `ToolCall` goes through Franki’s policy, [spoken confirmation](security.md) and audit checks. A `ToolMessage` carries the result back with the corresponding call ID. Successful tool names and verified changes to shell targets can be stored in the exchange’s `activity` column. These summaries stay out of the full-text index and diagnostic lines. Franki disables LangSmith tracing for retrieval and tool invocation to keep private data local.

Both providers use the same interruptible conversation loop. Each model response can request tools. Franki returns their results together and checks outstanding shell writes before speaking. A pending approval keeps the original request and unprocessed calls in memory. Franki validates and executes the approved call once outside the model loop, then continues with its result.

A new recording supersedes the active request. An already dispatched command can finish under its path locks. Franki retains no numbered work queue. Each attempt appends diagnostic events to a private JSON Lines file without an event count limit. The first line identifies the attempt so a late playback cannot add events to a retry. The debug log also reads older inline events. Live timers come from the running host and disappear when a call finishes. Usage metadata measures model and tool activity independently of the event history.

`ToolPolicy.authorize` combines a model’s optional `destructive` flag with local checks. Tree-sitter parses Bash syntax to identify common changes and literal targets for confirmation and history. A model can request more scrutiny but cannot grant approval. For confirmed actions Franki checks the original command, shell, working directory and observed targets again before launch. The executor passes the original text to the account’s shell via `asyncio.create_subprocess_exec`. Programs inherit the receiver’s privileges and environment regardless of the syntax recognized. When command results must stay local, the voice handler reports approved actions directly and `LocalReply` ends the model loop for routine commands.

## Run checks

```sh
uv sync --locked --group firmware
uv run --no-sync pytest -q
uv run --no-sync ruff check src tests scripts firmware/atom-echo/trust.py
node tests/test_ui.mjs
scripts/check-security.sh
```

For a live routing evaluation, run `uv run --no-sync python tests/evaluate_memory.py MODEL` with an installed local Ollama chat model. The five utterances in each row of `tests/conversations.tsv` are labeled by column. They start a conversation, continue it, switch subjects, return after an hour and request recall after expiration. Append `--held-out` for 100 additional utterances from `tests/conversations_heldout.tsv`. The evaluation uses a temporary database and reports routing accuracy and top-five keyword recall. It leaves your real archive alone.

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

## Comparing experimental capabilities

Open **Franki configuration → Feature flags**. Each switch starts off. Save to change how new requests run. **Disable all experimental features** saves the original routing immediately. You do not need to restart Franki. A request waiting for spoken approval keeps its original routing. The usual permission and privacy checks still apply.

- **Use a separate subagent for each external MCP server** gives Franki one delegate per connected integration with permitted tools. Each subagent can use only its own server’s permitted tools. The server named `obsidian` retains its vault-specific guidance. With this switch off, Franki uses permitted MCP tools directly. Existing installations inherit the previous Obsidian switch setting.
- **Computer** delegates shell work and verification. Commands still run with the host user's access. Delegation provides no operating system sandbox.
- **Memory** combines keyword search and exact entry retrieval. Forgetting still requires confirmation.
- **Show all primary capabilities** replaces top-level keyword selection. Enable computer delegation and combined memory search first. The external MCP switch works independently. Permissions can still hide unavailable capabilities.

To compare a switch, use the same question and model with it off and on. Check the debug log for the operations Franki actually used. Previous conversations may influence the result. To compare independent requests, temporarily turn off memory sharing under **Provider privacy**, then restore your setting. Keep it enabled for memory tests. Use disposable notes for change tests. A delegated operation can involve more model calls and additional API charges on a cloud provider.
