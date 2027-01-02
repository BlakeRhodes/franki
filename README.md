# franki

franki is a Linux assistant with browser chat and voice. Use **Chat** or **Talk** in a browser on the host or on a [phone over WireGuard](src/franki/docs/install.md#use-a-phone-over-wireguard). You can also speak through a paired **M5Stack ATOM Echo**. OpenAI or Ollama generates replies. For voice, Whisper transcribes English speech on the host and Piper speaks the reply on the device you used.

franki can remember conversations, [check and change her settings](src/franki/docs/settings.md), run shell commands and use external Model Context Protocol (MCP) tools. With memory sharing enabled, each Chat tab has its own conversation. Talk and Echo share a voice conversation until you say “Start a new conversation” or go 30 minutes without voice input.

Use **+** in Chat to compare images with a vision-capable reply model. To draw from Chat, Talk or Echo, enable [image generation](src/franki/docs/providers.md#images) separately. The optional local engine runs independently of Ollama. Open **Images** to preview, download, reuse or delete pictures.

By default, franki archives a conversation after six hours of inactivity. It leaves **Saved chats** and stays searchable in [Memory](src/franki/docs/memory.md). An archive timeout under 30 minutes can also end a voice conversation early.

[Documentation](src/franki/docs/index.md) · [Privacy and permissions](src/franki/docs/security.md) · [Troubleshooting](src/franki/docs/troubleshooting.md) · [Development](src/franki/docs/development.md)

## Start in a browser

Chat needs only a browser on the Linux host. For voice, add a microphone and speakers. The Echo, firmware tools and a LAN listener are optional.

> **Before your first request**, review **franki configuration → Memory & MCP tools**. Computer tools start enabled. Anyone using the signed-in browser or paired Echo can request shell commands with your Linux account’s permissions. Some commands run immediately. Clear **Enable computer tools** to disable shell commands. Under **Provider privacy**, sharing of memory, file contents and command output starts enabled.

With Git and [uv](https://docs.astral.sh/uv/getting-started/installation/) installed, use a regular Linux account. If you already have a checkout, start in its root and skip the first two lines.

```sh
git clone https://github.com/BlakeRhodes/franki.git
cd franki
mkdir -p -m 700 .local
uv sync --locked
uv run --no-sync python -m franki.assets
uv run --no-sync franki
```

For chat alone, you can skip the `franki.assets` command. It downloads and verifies the speech models for voice requests. Leave franki running. A fresh installation listens only on this computer. For an existing installation, check the [startup options and saved network settings](src/franki/docs/install.md) first.

1. Open [franki](http://127.0.0.1:8766/). By default, run `cat .local/admin.key` in a private terminal in the same directory and enter that key. If [OpenID Connect](src/franki/docs/install.md#sign-in-with-keycloak) is configured, choose **Sign in with Keycloak** or the configured provider. Keep the entire `.local/` directory private.
2. Review the permissions above. Under **Model & character**, configure [OpenAI or Ollama](src/franki/docs/providers.md) and choose **Save settings**. OpenAI API usage can incur charges. For local inference, use an installed, tool-capable model on a local Ollama server.
3. In **Chat**, type “What is two plus two?” and press **Enter** or **Send**. Try “And double that?” for a follow-up. **Shift+Enter** adds a line. Use **New chat** to start fresh or select a conversation in the **[Saved chats](src/franki/docs/memory.md)** sidebar. Use the panel icon to hide or reopen it. For actions that need confirmation, review the details in Chat and choose **Approve** or **Cancel** within 60 seconds.
4. To try voice, tap **Talk** in the header, allow microphone access and wait for **Listening…**. Ask “What is two plus two?” Pause for about 2½ seconds or tap **Send**. Hold and release for longer pauses. Adjust the three-minute limit under **franki configuration → Voice recording**.
5. For voice diagnostics, open **Debug log → Latest request**. Look for the transcript, reply and playback in order. Without a configured model, you can still test transcription. Expect `not_configured` and no spoken answer.

Open **[Skills](src/franki/docs/skills.md)** to review and install a skill from a local SKILL.md or GitHub. Ask “Find skills for CSV” in Chat or by voice, then “Install skill one” to review the first result. Every new skill starts **Unreviewed** and inactive, with all extra permissions off. To try it by name, open **Skills → Installed → Review**, select **Restricted**, leave the boxes unchecked and choose **Save permissions**. Only **Trusted** skills can activate automatically.

For phone access, see [Use a phone over WireGuard](src/franki/docs/install.md#use-a-phone-over-wireguard). This optional HTTPS listener accepts one configured tunnel peer.

Stop a foreground server with **Ctrl+C**. To start it again, run `uv run --no-sync franki` from the same directory. The [documentation](http://127.0.0.1:8766/docs/) is available while the host is running, even before sign-in.

## Add an ATOM Echo

Use the original ESP32-PICO-D4 board. [Build and flash the firmware](src/franki/docs/firmware.md) with this host’s public CA, then [pair the Echo, restrict network access and test speech](src/franki/docs/network.md). The Echo needs only the audio listener. Keep the browser port off the LAN.

**Upgrading an existing Echo?** The receiver requires WebSockets over TLS 1.3. Upgrade older firmware over USB before switching receivers. Rotate any device key previously sent over plaintext.

When the light is green, tap the front button and wait for red before speaking. Pause or tap again to send. You can also hold the button while speaking and release to send. Wait for spoken replies to finish before starting another request.

## Run one request in the background

Check **Run in background** before sending a message, or say “In the background, compare the two proposals.” Wait for the task number. You can then close the tab, disconnect the Echo or start another conversation. Open the **Tasks** tab to review approvals, cancel work or read results. [Background tasks and restart behavior](src/franki/docs/memory.md#background-tasks).

## What to try next

| Goal | Try it |
| --- | --- |
| Check how franki works | Ask “Check your documentation for the Echo light colors.” Look for `docs.lookup` under **Debug log → Tools**. |
| Check live settings | Ask “What reply model are you using?” Look for `settings.get` in the log. |
| Change a preference | Ask “Set your grumble volume to 30 percent.” [See which changes need approval](src/franki/docs/settings.md). |
| Check a calculation | Ask “Convert 1,200 pounds to grams.” The [built-in utilities](src/franki/docs/tools.md) run locally. Results go to your reply model. |
| Look up public facts | [Configure web search and review what gets shared](src/franki/docs/web-search.md). Search starts off. |
| Recall a preference | With [memory sharing](src/franki/docs/memory.md) enabled, say “Remember that I prefer green tea.” Search for “tea” in **Memory**. |

During voice requests, you may hear a short grumble. Tap during a grumble to interrupt the current request and start another. Commands already running may finish.

When franki asks for spoken approval, review **Debug log → Confirmations**. After the prompt finishes, use the same browser tab or Echo to say “Yes” or “Cancel” within 60 seconds. Check [what needs confirmation](src/franki/docs/security.md) before enabling tools.

## Where your data goes

franki stores chat messages, recordings, transcripts, replies, settings and databases under `.local/` by default. Installed skill files live separately in `~/.franki/skills/` on the host. File and audit retention default to indefinite. Archiving a chat leaves its messages in memory. The selected reply provider receives the current message or transcript and character prompt when generating an answer. [Sharing settings](src/franki/docs/providers.md) control additional context. Even with all three sharing options off, settings, documentation and utility results can reach the model. Enabled tools can contact other services. See [storage, backups and recovery](src/franki/docs/operations.md) before updating or moving an installation.
