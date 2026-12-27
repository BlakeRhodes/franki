# Models and privacy

Open **Franki configuration → Model & character**. Choose one provider. Whisper handles English transcription on the host and Piper turns the answer into speech. The selected model handles topic selection and answers.

Use the sidebar or the menu at the top on smaller screens to switch to **Provider privacy**. You can move between sections without losing edits. **Save settings** applies model, character and privacy together.

## OpenAI

1. Create an API key for your project using the [OpenAI API quickstart](https://developers.openai.com/api/docs/quickstart). API usage is billed separately from ChatGPT.
2. Select **OpenAI** and a model your API project can access. The dropdown is a list built into Franki. Its default is `gpt-6.3-astra`. Selecting a name does not confirm account access.
3. Enter the key in **OpenAI API key**. On later saves, leaving this blank preserves it. To clear it, select **Remove saved API key** and save.

Franki uses the Responses API. Topic selection and answering can make separate requests, with additional requests for tool results, research and verification. The [history budget](memory.md) is a ceiling. Long inputs can cost more. Check the context window and pricing for the model you select before extended sessions.

## Ollama

Install [Ollama for Linux](https://docs.ollama.com/linux) on the host. If it is already running as a service, use that service. Otherwise run `ollama serve` in a separate terminal. Install a model that fits your system and supports [structured output](https://docs.ollama.com/capabilities/structured-outputs) and [tool calls](https://docs.ollama.com/capabilities/tool-calling). For example, use the [Ollama CLI](https://docs.ollama.com/cli) to download and list a model.

```sh
ollama pull qwen3
ollama ls
```

Select **Ollama**, enter the server base URL (normally `http://127.0.0.1:11434`), select **Load installed models** and choose the installed model. Franki does not install models for you. Local Ollama needs no OpenAI key.

Franki checks the [loaded model’s context length](https://docs.ollama.com/api/ps) when preparing a tool session. When available, this lets Franki reserve room for the current request, instructions, tools and answer. If the server omits its allocation, Franki uses the normal history ceiling and the server may truncate a long request. Check [Ollama context length](https://docs.ollama.com/context-length) if earlier exchanges disappear.

For local inference use a locally installed model on the host. A remote server or [cloud model](https://docs.ollama.com/quickstart) can send data off this computer. Use a trusted HTTPS endpoint for a remote service. Enter the final base URL without credentials, query parameters or `/api/chat`. Franki does not follow redirects.

## Long requests

Both providers can continue researching, writing and reviewing a report in one conversation. Franki sets no overall deadline or allowance for model requests and tool calls. Provider context windows, individual tool timeouts and storage limits still apply. For a billed provider, check your account settings before extended use. A new recording interrupts the foreground request. For managed reports use **Stop** above the tabs. Changing model or research settings can interrupt queued and running reports.

## Decide what the provider may receive

> **All three sharing options start enabled.** When generating an answer, Franki sends the current transcript and character prompt to the selected provider. Computer status, directory listings and file reads are all shell output. They reach the model only when both file and command sharing are enabled. These controls govern what Franki returns to the provider. A shell command can itself use the network and read any data available to the account. Disable [computer tools](tools.md) separately to prevent shell execution.

| Under Provider privacy | What clearing the box does |
| --- | --- |
| Share file contents and external tool results | Pauses external MCP tools. File reads and command results go directly to local speech. |
| Share command output with the reply provider | Keeps command results out of the model request, later history and retrieval. Command output can reach the model only when both file and command sharing are enabled. |
| Share saved memories, topic titles and earlier conversation history | Omits the router preview, earlier exchanges, past tool summaries and automatic archive matches. Disables memory searches, reads and forgetting through the model. Local archiving and saving notes can continue. |

The separate [Web research](web.md) controls start **off**. Both web switches must be on before the model can request and receive web content.

File sharing lets Franki send document titles and selected text from **Files** to the reply provider across conversations. With web research and web sharing on, Franki can send retrieved passages from downloaded papers during that request. Searching papers retained by earlier reports additionally requires file sharing. File sharing controls reading existing reports. The model can still write a new answer with sharing off.

Franki can send text from the [bundled guides](tools.md) to the model even when all three options are off. She interprets spoken approvals locally. Those exchanges can still be archived and later shared as eligible conversation history.

If either file or command sharing is off, a shell call ends the request with a local response. Franki cannot pass its output back to the model for further steps or verification.

The choices apply to future requests. Franki conservatively filters older entries when their source is uncertain. Changes cannot retract data already sent or delete local archives. The signed-in [Memory tab](memory.md) searches the full archive locally, even when sharing is off.

## Save and test

Edit **Franki’s character prompt** for tone and length. Keep secrets out of the prompt. Select **Save settings** and record a new question. Saving interrupts the active request and clears pending approvals. Queued replies keep their earlier model settings and can fail if sharing permissions changed.

Ask “What is two plus two?” In **Debug log → Latest request**, look for `franki.response` followed by `franki.speech`. Listen in the tab that started the recording or watch the Echo turn cyan as it speaks, then green. Use a fresh question to test playback, tools and memory. [Retry latest](troubleshooting.md) skips tools and history and gives a written result only for browser recordings.

If models fail to load or the answer never arrives, use [logs and troubleshooting](troubleshooting.md).

---

Next → [Review security and confirmations](security.md)
