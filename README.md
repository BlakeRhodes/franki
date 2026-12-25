# Franki

Franki is a voice assistant for Linux. Talk through a browser on the host, a paired **M5Stack ATOM Echo**, or both. Whisper transcribes English speech on the host. OpenAI or Ollama generates the reply, and Piper speaks it on the device you used.

Franki can remember conversations, research questions, run shell commands and use external Model Context Protocol (MCP) tools.

[Setup guide](src/franki/docs/index.md) · [Privacy and permissions](src/franki/docs/security.md) · [Troubleshooting](src/franki/docs/troubleshooting.md) · [Development](src/franki/docs/development.md)

## Start in a browser

You can try Franki with a microphone, speakers and a browser on the Linux host. The Echo, firmware tools and a LAN listener are optional.

> **Before your first request**, review **Franki configuration → Memory & MCP tools**. Computer tools start enabled. Anyone using the signed-in browser or paired Echo can request shell commands with your Linux account’s permissions. Some commands run immediately. Clear **Enable computer tools** to disable shell commands. Under **Provider privacy**, sharing of memory, file contents and command output starts enabled.

With Git and [uv](https://docs.astral.sh/uv/getting-started/installation/) installed, use a regular Linux account. If you already have a checkout, start in its root and skip the first two lines.

```sh
git clone https://github.com/BlakeRhodes/franki.git
cd franki
mkdir -p -m 700 .local
uv sync --locked
uv run --no-sync python -m franki.assets
uv run --no-sync franki
```

The first setup downloads packages and verifies the speech models. Leave Franki running. A fresh installation listens only on this computer. For an existing installation, check the [startup options and saved network settings](src/franki/docs/install.md) first.

1. In another private terminal in the same directory, run `cat .local/admin.key`. Sign in at [Franki](http://127.0.0.1:8766/) with that key. Keep the key and the entire `.local/` directory private.
2. Review the permissions above. Under **Model & character**, configure [OpenAI or Ollama](src/franki/docs/providers.md) and choose **Save settings**. OpenAI API usage can incur charges. For local inference, use an installed, tool-capable model on a local Ollama server.
3. Tap **Talk** in the header, allow microphone access and wait for **Listening…**. Ask “What is two plus two?” Pause for about 2½ seconds or tap **Send**. Hold and release for longer pauses.
4. Open **Debug log → Latest request**. Look for the transcript, reply and playback in order. Without a configured model, you can still test transcription. Expect `not_configured` and no spoken answer.

Stop a foreground server with **Ctrl+C**. To start it again, run `uv run --no-sync franki` from the same directory. The [bundled guides](http://127.0.0.1:8766/docs/) are available while the host is running, even before sign-in.

## Add an ATOM Echo

Use the original ESP32-PICO-D4 board. [Build and flash the firmware](src/franki/docs/firmware.md) with this host’s public CA, then [pair the Echo, restrict network access and test speech](src/franki/docs/network.md). The admin page stays on the host.

**Upgrading an existing Echo?** The receiver requires WebSockets over TLS 1.3. Upgrade older firmware over USB before switching receivers. Rotate any device key previously sent over plaintext.

When the light is green, tap the front button and wait for red before speaking. Pause or tap again to send. You can also hold the button while speaking and release to send. Wait for spoken replies to finish before starting another request.

## What to try next

| Goal | Try it |
| --- | --- |
| Check how Franki works | Ask “Check your documentation for the Echo light colors.” Look for `docs.lookup` under **Debug log → Tools and sources**. |
| Recall a preference | With [memory sharing](src/franki/docs/memory.md) enabled, say “Remember that I prefer green tea.” Search for “tea” in **Memory**. |
| Research a question | [Enable a direct source](src/franki/docs/web.md) such as Wikipedia, then ask “Look up Ada Lovelace on Wikipedia.” Web research starts off. General search, extraction and headless Chromium use separate, optional services. |
| Keep working during a longer request | Add “in the background” to the request. Wait for a task number, then ask “What are you working on?” See [background tasks and MCP tools](src/franki/docs/tools.md). |

For general search, you can [run SearXNG locally with Podman](src/franki/docs/web.md#run-local-searxng-with-podman). The example configuration forwards queries to DuckDuckGo.

While Franki is working, you may hear a short grumble. Tap during a grumble to interrupt the current request and start another. Commands already running may finish.

When Franki asks for approval, review **Debug log → Confirmations**. After the prompt finishes, use the same browser tab or Echo to say “Yes” or “Cancel” within 60 seconds. Check [what needs confirmation](src/franki/docs/security.md) before enabling tools.

## Where your data goes

Franki stores recordings, transcripts, replies, settings and databases under `.local/` by default. Retention defaults to indefinite. The selected reply provider receives the current transcript and character prompt when generating an answer. [Sharing settings](src/franki/docs/providers.md) control additional context, and enabled tools can contact other services. See [storage, backups and recovery](src/franki/docs/operations.md) before updating or moving an installation.
