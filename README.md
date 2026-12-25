# Franki

Franki turns an original M5Stack ATOM Echo into a voice assistant. Tap and release the front button, wait for the red light and speak. Pause for about 2½ seconds or tap again to send. Hold-to-talk also works. A Linux host transcribes English speech with Whisper, gets a reply from OpenAI or Ollama and reads it back using Piper. Franki can also remember things, work with local files and use MCP tools.

**[Start here](src/franki/docs/index.md)** for a new installation. If the receiver is running, open [Franki](http://127.0.0.1:8766/) or the [local documentation](http://127.0.0.1:8766/docs/) on the host.

> **Upgrading an existing Echo?** The receiver requires WebSockets over TLS 1.3. [Build and flash the firmware with the host’s public CA](src/franki/docs/firmware.md) before switching the receiver. Rotate any device key previously sent over plaintext. Keep the firewall restrictions and [review security](src/franki/docs/security.md). Provider sharing starts enabled.

> **[Computer tools](src/franki/docs/tools.md) start enabled.** Franki runs commands directly with the Linux account’s permissions, including file and network access. Anyone who can use the paired Echo can request commands. Confirmation checks cannot predict every effect of a program.

## First installation

1. [Install the host software](src/franki/docs/install.md) and sign in locally.
2. [Build and flash the original ATOM Echo](src/franki/docs/firmware.md) over USB.
3. [Pair it, restrict network access and test speech](src/franki/docs/network.md).
4. [Choose a reply model and review privacy](src/franki/docs/providers.md).

## While Franki works

Short, wordless grumbles start after about three seconds. Tap during a grumble to interrupt it and speak. Adjust **Working sounds** in Franki configuration. For longer requests, say “Do that in the background” or let Franki switch automatically. Ask “What are you working on?” for progress. [See task controls and examples](src/franki/docs/tools.md).

## Reference

- [Security and spoken confirmation](src/franki/docs/security.md)
- [Linux computer access and external MCP tools](src/franki/docs/tools.md)
- [Search conversations, save notes and manage memory](src/franki/docs/memory.md)
- [Storage, updates and recovery](src/franki/docs/operations.md)
- [Debug log and troubleshooting](src/franki/docs/troubleshooting.md)
- [Development, testing and keeping private files out of Git](src/franki/docs/development.md)
