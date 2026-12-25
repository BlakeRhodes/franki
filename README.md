# Franki

Talk to Franki in a browser on the host or through an original M5Stack ATOM Echo. A Linux host transcribes English speech with Whisper, gets a reply from OpenAI or Ollama and reads it back using Piper. Franki can remember conversations, run shell commands and use MCP tools.

**[Start here](src/franki/docs/index.md)** for a new installation. If the receiver is running, open [Franki](http://127.0.0.1:8766/) or the [local documentation](http://127.0.0.1:8766/docs/) on the host.

> **Upgrading an existing Echo?** The receiver requires WebSockets over TLS 1.3. [Build and flash the firmware with the host’s public CA](src/franki/docs/firmware.md) before switching the receiver. Rotate any device key previously sent over plaintext. Keep the firewall restrictions and [review security](src/franki/docs/security.md). Provider sharing starts enabled.

> **[Computer tools](src/franki/docs/tools.md) start enabled.** Franki runs commands directly with the Linux account’s permissions, including file and network access. Anyone using the paired Echo or signed-in browser can request commands. Confirmation checks cannot predict every effect of a program.

## First installation

1. [Install the host software](src/franki/docs/install.md) and sign in locally.
2. [Build and flash the original ATOM Echo](src/franki/docs/firmware.md) over USB.
3. [Pair it, restrict network access and test speech](src/franki/docs/network.md).
4. [Choose a reply model and review privacy](src/franki/docs/providers.md).

## Talk in the browser

After [installing the host](src/franki/docs/install.md) and [choosing a reply model](src/franki/docs/providers.md), open [Franki](http://127.0.0.1:8766/), sign in and tap **Talk** in the header. No Echo is required. Allow microphone access and wait for **Listening…**. Pause or tap **Send** to finish. Hold and release for longer pauses. See [browser controls and privacy](src/franki/docs/index.md).

## Use the Echo

**Tap and release the front button when the light is green.** Speak when it turns red. Pause for about 2½ seconds or tap again to send. For longer pauses, hold the button while speaking and release to send. Check **ATOM Echo setup** for the controls your [firmware](src/franki/docs/firmware.md) supports.

- **While waiting**, you may hear a wordless grumble after about three seconds. Tapping during a grumble starts a new recording and interrupts the foreground request. Let spoken replies finish before pressing the button.
- **To keep working while you ask another question**, include “in the background” in the request. Long requests can also switch automatically after about 15 seconds. Wait for the task number, then ask “What are you working on?” [See task controls](src/franki/docs/tools.md).
- **When Franki asks for confirmation**, wait for the prompt to finish. Within 60 seconds, make a new recording saying “Yes” to approve that action or “Cancel” to decline. Follow progress and [confirmations](src/franki/docs/security.md) in **Debug log**.

## Reference

- [Optional web research, direct knowledge sources and headless Chromium](src/franki/docs/web.md)
- [Run local SearXNG with Podman](src/franki/docs/web.md#run-local-searxng-with-podman)
- [Security and spoken confirmation](src/franki/docs/security.md)
- [Linux computer access and external MCP tools](src/franki/docs/tools.md)
- [Search conversations, save notes and manage memory](src/franki/docs/memory.md)
- [Storage, updates and recovery](src/franki/docs/operations.md)
- [Debug log and troubleshooting](src/franki/docs/troubleshooting.md)
- [Development, testing and keeping private files out of Git](src/franki/docs/development.md)
