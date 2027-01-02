# Models and privacy

Open **franki configuration → Model & character**. Choose one provider. Chat sends typed messages and displays written replies. For voice, Whisper transcribes English speech on the host and Piper reads the reply aloud. The selected model handles answers, summarization and knowledge extraction. Configure optional embeddings separately in [Semantic search](memory.md).

Use the sidebar or the menu at the top on smaller screens to switch to **Provider privacy**. You can move between sections without losing edits. **Save settings** applies model, character and privacy together.

## Switch providers and models

Select a different model for the new provider and save both together. In the browser, choosing OpenAI selects the default model. Choosing Ollama loads the server’s installed models and asks you to select one. Check the selection before saving.

You can also [ask franki to change settings](settings.md). For example, “Switch to OpenAI and use GPT-6.2 Sol.” The proposal should show both the old and new provider and model. Switching to OpenAI requires a model from franki’s built-in list. Switching to Ollama rejects those OpenAI choices. These local checks cannot verify account access or whether an Ollama model is installed. Test with a fresh request.

## OpenAI

1. Create an API key for your project using the [OpenAI API quickstart](https://developers.openai.com/api/docs/quickstart). API usage is billed separately from ChatGPT.
2. Select **OpenAI** and a model your API project can access. The dropdown is a list built into franki. Its default is `gpt-6.3-astra`. Selecting a name does not confirm account access.
3. Enter the key in **OpenAI API key**. On later saves, leaving this blank preserves it. To clear it, select **Remove saved API key** and save.

franki uses the Responses API and chooses the conversation locally. The [OpenAI model endpoint](https://developers.openai.com/api/reference/resources/models/methods/retrieve) omits context length, so franki estimates the available window for the built-in models. Tool results, verification and background memory maintenance can involve additional requests. The [history budget](memory.md) is a ceiling. Long inputs can cost more. Check the context window and pricing for the model you select before extended sessions.

## Ollama

Install [Ollama for Linux](https://docs.ollama.com/linux) on the host. If it is already running as a service, use that service. Otherwise run `ollama serve` in a separate terminal. Install a model that fits your system and supports [structured output](https://docs.ollama.com/capabilities/structured-outputs) and [tool calls](https://docs.ollama.com/capabilities/tool-calling). For example, use the [Ollama CLI](https://docs.ollama.com/cli) to download and list a model.

```sh
ollama pull qwen3
ollama ls
```

Select **Ollama**, enter the server base URL (normally `http://127.0.0.1:11434`), select **Load installed models** and choose the installed model. franki does not install models for you. Local Ollama needs no OpenAI key.

Set context length in Ollama. franki reads the [loaded model’s allocation](https://docs.ollama.com/api/ps) when preparing a tool session. If the model has yet to load, franki checks again after the first model response that requests tools. While the allocation is unknown, franki assumes an 8,192-token window and may omit older history. Check [Ollama context length](https://docs.ollama.com/context-length) if earlier exchanges disappear.

For local inference use a locally installed model on the host. A remote server or [cloud model](https://docs.ollama.com/quickstart) can send data off this computer. Use a trusted HTTPS endpoint for a remote service. Enter the final base URL without credentials, query parameters or `/api/chat`. franki does not follow redirects.

## Images

### Ask about images

Choose a reply model with vision support and enable file sharing under **Provider privacy**. In Chat, choose **+**, paste an image or drop files into the thread. Attach up to four still PNG, JPEG or WebP files, each at most 12 MiB, 16 megapixels and 8,192 pixels per side. Type a question and send it. For example, try “How do the two layouts differ?” and then “Which has more windows?”

Uploads enter **Images** immediately. Removing a draft attachment leaves that copy in the gallery. The reply provider receives resized copies with the message. With memory sharing enabled, a request can include up to four images across the current request and recent eligible exchanges, newest exchanges first. This includes generated pictures. Changing the reply provider can therefore share recent images with another service. Turn off memory sharing to omit earlier images or file sharing to stop image input. The gallery keeps originals, which can include embedded metadata. Text replies and descriptions follow the usual memory rules.

### Generate locally

Generation starts disabled. Choose **franki configuration → Image generation** and leave the engine on **stable-diffusion.cpp**. Select **Z-Image-Turbo** or **FLUX.2 Klein 4B**, open **Manage models**, review sizes, licenses and free space, then choose **Install and verify**. The managed Linux x86-64 CUDA build needs a compatible NVIDIA driver and `/usr/bin/unzip`. The initial Z-Image installation needs about 9.5 GB including the cached archive. For command-line installation, preview first and then run the second command to download.

```sh
uv run --no-sync python -m franki.image_assets
uv run --no-sync python -m franki.image_assets --install
```

Add `--model "FLUX.2 Klein 4B"` for the other profile or `--data-dir PATH` for a custom data directory. The installer verifies pinned SHA-256 digests including cached downloads. Alternatively, expand **Existing installation** and enter trusted absolute paths for sd-cli and matching weights. Blank fields use managed files. See the upstream [Z-Image](https://github.com/leejet/stable-diffusion.cpp/blob/master/docs/models/z_image.md) and [FLUX.2](https://github.com/leejet/stable-diffusion.cpp/blob/master/docs/models/flux2.md) component guides.

Enable generation, save and choose **Test engine**. **Generate test image** saves a real picture. Balanced uses eight Euler steps for Z-Image-Turbo or four for Klein, with guidance 1.0 and a default size of 1024 × 1024. Leave the seed blank for a random value. Automatic selects the NVIDIA GPU with the most free memory. For allocation errors, enable CPU offloading, choose another GPU or reduce the resolution. CPU-only inference can exceed the five-minute limit. Each job runs in its own process, one at a time. Local generation uses installed files offline and never switches to a cloud engine. For fully local requests also choose a local reply model and keep remote integrations disabled.

Try “Draw a watercolor of a mountain village” in **Chat**, **Talk** or on the Echo. The reply model writes the prompt. The host selects the engine and model. To keep talking during generation, select **Run in background** or say “Run a background task to draw a mountain village.” Check **Tasks** and **Images**. **Stop** interrupts a foreground chat. Cancelling a remote request may still incur charges.

### Use another generator

Changing the image engine leaves the reply model unchanged. A remote generator receives the generated prompt, which can include details from the conversation. Enable file sharing for remote generation from the agent.

- For an **OpenAI-compatible server**, enter the API base URL including any version prefix, model name and optional bearer token. Remote bearer tokens require HTTPS. The server must list the model through `GET /models` and return one `b64_json` image from `POST /images/generations`. Changing the server clears its saved credential unless you supply a new one.
- **OpenAI Images** uses the OpenAI key saved under **Model & character**. Enter the GPT Image model, select quality and acknowledge prompt sharing and API costs. See the [OpenAI image guide](https://developers.openai.com/api/docs/guides/image-generation).

**Test engine** checks availability without ordering an image. **Generate test image** uses the saved engine and can incur charges. Use **Images** to filter uploads and results, inspect prompts and dimensions, open linked conversations, download originals, reattach images or confirm permanent deletion.

## Web search and privacy

An external search service can receive queries and full URLs even when your reply model runs locally. Review [what leaves the host](web-search.md) before enabling search.

## Long requests

Both providers can make multiple model requests and tool calls in one conversation. Provider context windows and individual tool timeouts apply. For a billed provider, check your account settings before extended use. Use **Stop** for a chat request. Starting a new recording can interrupt a voice request. Changing models interrupts either kind of request.

## Decide what the provider may receive

> **All three sharing options start enabled.** When generating an answer, franki sends the current message or transcript and character prompt to the selected provider. System readings, shell output and file reads reach the model only when both file and command sharing are enabled. These controls govern what franki returns to the provider. A shell command can itself use the network and read any data available to the account. Disable [computer tools](tools.md) separately to prevent shell execution.

| Under Provider privacy | What clearing the box does |
| --- | --- |
| Share file contents and external tool results | Pauses external MCP tools, skill use and AI skill review. File reads and command results stay local for display or speech. |
| Share command output with the reply provider | Keeps command results out of the model request, later history and retrieval. Command output can reach the model only when both file and command sharing are enabled. |
| Share saved memories, topic titles and earlier conversation history | Omits earlier exchanges, past tool summaries and learned knowledge. Disables memory searches, reads and forgetting through the model. Local archiving and saving notes can continue. |

Even with all three options off, the reply model can receive [settings results](settings.md) as well as [documentation and utility results](tools.md). A configuration lookup can include service addresses, the character prompt, integration names and permissions. Keep secrets out of these fields. franki handles approvals locally. Eligible exchanges can appear in later conversation history.

If either file or command sharing is off, a shell or system monitoring call ends the request with a local response. franki cannot pass its output back to the model for further steps or verification.

The choices apply to future requests. franki conservatively filters older entries when their source is uncertain. Changes cannot retract data already sent or delete local archives. The signed-in [Memory tab](memory.md) can browse the archive and search by keyword locally, even when sharing is off. Turning off memory sharing also pauses automatic indexing and learning.

[Skills](skills.md) use a local scanner. **Request AI review** separately sends up to 12,000 characters of package text and file names to the selected provider, without tools or chat history. Review can incur charges. During skill use, the model receives the selected instructions and file list. Prior conversations and memory lookups require both memory sharing and the skill’s read permission.

## Save and test

Edit **franki’s character prompt** for tone and length. Keep secrets out of the prompt. Select **Save settings** and type or record a new question. Saving interrupts the active request and clears pending approvals. Queued replies keep their earlier model settings and can fail if sharing permissions changed.

Ask “What is two plus two?” Open **Debug log → Latest request**. For Chat, look for `franki.chat` followed by `franki.response`. For voice, check `franki.stt`, `franki.response` and `franki.speech` in order. [Retry latest recording](troubleshooting.md) applies only to voice recordings and skips tools and history.

If models fail to load or the answer never arrives, use [logs and troubleshooting](troubleshooting.md).

---

Next → [Review security and confirmations](security.md)
