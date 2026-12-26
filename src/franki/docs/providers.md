# Models and privacy

Open **Franki configuration → Model & character**. Choose one provider. Whisper handles English transcription on the host and Piper turns the answer into speech. The selected model handles topic selection and answers.

Use the sidebar or the menu at the top on smaller screens to switch to **Provider privacy**. You can move between sections without losing edits. **Save settings** applies model, character, privacy and task limits together.

## OpenAI

1. Create an API key for your project using the [OpenAI API quickstart](https://developers.openai.com/api/docs/quickstart). API usage is billed separately from ChatGPT.
2. Select **OpenAI** and a model your API project can access. The dropdown is a list built into Franki. Its default is `gpt-6.3-astra`. Selecting a name does not confirm account access.
3. Enter the key in **OpenAI API key**. On later saves, leaving this blank preserves it. To clear it, select **Remove saved API key** and save.

Franki uses the Responses API. Topic selection and answering can make separate requests, with additional requests for tool results, verification and background work. The [history budget](memory.md) is a ceiling. Long inputs can cost more. Check the context window and pricing for the model you select before extended sessions.

## Ollama

Install [Ollama for Linux](https://docs.ollama.com/linux) on the host. If it is already running as a service, use that service. Otherwise run `ollama serve` in a separate terminal. Install a model that fits your system and supports [structured output](https://docs.ollama.com/capabilities/structured-outputs) and [tool calls](https://docs.ollama.com/capabilities/tool-calling). For example, use the [Ollama CLI](https://docs.ollama.com/cli) to download and list a model.

```sh
ollama pull qwen3
ollama ls
```

Select **Ollama**, enter the server base URL (normally `http://127.0.0.1:11434`), select **Load installed models** and choose the installed model. Franki does not install models for you. Local Ollama needs no OpenAI key.

Franki checks the [loaded model’s context length](https://docs.ollama.com/api/ps) when preparing a tool session. When available, this lets Franki reserve room for the current request, instructions, tools and answer. If the server omits its allocation, Franki uses the normal history ceiling and the server may truncate a long request. Check [Ollama context length](https://docs.ollama.com/context-length) if earlier exchanges disappear.

For local inference use a locally installed model on the host. A remote server or [cloud model](https://docs.ollama.com/quickstart) can send data off this computer. Use a trusted HTTPS endpoint for a remote service. Enter the final base URL without credentials, query parameters or `/api/chat`. Franki does not follow redirects.

## Task resource limits

Open **Franki configuration → Task resource limits**. The defaults apply to new and existing installations.

| Resource | Foreground | Background initial | Background maximum | Increase |
| --- | ---: | ---: | ---: | ---: |
| Model requests | 8 | 32 | 128 | 16 |
| Tool attempts | 12 | 48 | 256 | 32 |
| Active seconds | 180 | 3,600 | 3,600 | None |

Use positive whole numbers. Each initial background allowance must fit its maximum. Larger allowances may increase provider charges. These limits do not set a spending cap.

- **Usage threshold** defaults to 75%. A productive task can move to the background after six model requests or nine tool attempts. Clear the first checkbox to disable this trigger. **Move after** still applies to unfinished requests, by default after 15 seconds from the end of recording.
- **Extend at** defaults to 80%. Franki can increase just the allowance in use, up to its maximum. For example, at 26 of 32 model requests, recent progress can raise the allowance to 48. Each further increase requires new evidence. Clear the extension checkbox to keep the initial allowances.
- Routing, verification and final answers use the model allowance. Planning, malformed requests, duplicates and denials use the tool allowance. Approving a proposed change does not charge the change twice. Waiting for a spoken decision stops the active clock.

See [background tasks and resumption](tools.md) and [debugging a paused task](troubleshooting.md).

## Decide what the provider may receive

> **All three sharing options start enabled.** When generating an answer, Franki sends the current transcript and character prompt to the selected provider. Computer status, directory listings and file reads are all shell output. They reach the model only when both file and command sharing are enabled. These controls govern what Franki returns to the provider. A shell command can itself use the network and read any data available to the account. Disable [computer tools](tools.md) separately to prevent shell execution.

| Under Provider privacy | What clearing the box does |
| --- | --- |
| Share file contents and external tool results | Pauses external MCP tools. File reads and command results go directly to local speech. |
| Share command output with the reply provider | Keeps command results out of the model request, later history and retrieval. Command output can reach the model only when both file and command sharing are enabled. |
| Share saved memories, topic titles and earlier conversation history | Omits the router preview, earlier exchanges, past tool summaries and automatic archive matches. Disables memory searches, reads and forgetting through the model. Local archiving and saving notes can continue. |

The separate [Web research](web.md) controls start **off**. Both web switches must be on before the model can request and receive web content.

Franki can send text from the [bundled guides](tools.md) to the model even when all three options are off. She interprets spoken approvals and task controls locally. Those exchanges can still be archived and later shared as eligible conversation history.

If either file or command sharing is off, a shell call ends the task with a local response. Franki cannot pass its output back to the model for further steps or verification. Resuming a paused [background task](tools.md) requires memory sharing, access to the original exchange and the same file, command and web sharing settings.

The choices apply to future requests. Franki conservatively filters older entries when their source is uncertain. Changes cannot retract data already sent or delete local archives. The signed-in [Memory tab](memory.md) searches the full archive locally, even when sharing is off.

## Save and test

Edit **Franki’s character prompt** for tone and length. Keep secrets out of the prompt. Select **Save settings** and record a new question. Saving pauses background tasks and clears pending approvals. Queued replies keep their earlier model settings and can fail if sharing permissions changed.

Ask “What is two plus two?” In **Debug log → Latest request**, look for `franki.response` followed by `franki.speech`. Listen in the tab that started the recording or watch the Echo turn cyan as it speaks, then green. Use a fresh question to test playback, tools and memory. [Retry latest](troubleshooting.md) skips tools and history and gives a written result only for browser recordings.

If models fail to load or the answer never arrives, use [logs and troubleshooting](troubleshooting.md).

---

Next → [Review security and confirmations](security.md)
