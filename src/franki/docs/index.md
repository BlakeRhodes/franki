# Get started with Franki

Speak through the browser on your Linux computer or a paired ATOM Echo. Franki transcribes it locally, sends text to your chosen reply model and speaks the answer on the device you used.

> **Before you pair**, read [what the Echo can access](security.md). Anyone who can use it can issue requests. The encrypted receiver needs [firmware built with this installation’s CA](firmware.md).

## Talk in the browser

1. [Install and start the host](install.md), sign in at [Franki](http://127.0.0.1:8766/) and [choose a model](providers.md). You can skip Echo setup. Review [tool access](security.md) before speaking.
2. Open **Talk** and tap **Talk**. Allow microphone access and wait for **Listening…**. The level meter shows microphone input. Whisper updates a draft every few seconds when available. Only the final transcript can start a request.
3. Pause for about 2½ seconds or tap **Send**. For longer pauses, hold the button while speaking and release to send. You can also focus the button and use Space or Enter. **Cancel** or Escape discards the recording. Recordings stop at 29 seconds.
4. Listen in the browser. Tap during a working sound to interrupt and start again. For [spoken approval](security.md), wait for playback to finish and make a fresh recording in the same tab. See **Debug log → Confirmations** to review a pending action.

The browser shares the Echo’s [memory](memory.md), [tools and background tasks](tools.md), [provider settings](providers.md) and [storage rules](operations.md). The Talk tab shows the last 20 turns in this page. Closing it clears that view and pauses its background tasks. It does not delete saved recordings or conversations.

One browser voice connection and one Echo can stay connected. Finish the current foreground exchange on one before using the other. Leaving Talk during a recording cancels the microphone. After you send a request, keep the browser tab open to hear replies and task announcements.

## Set up a new Echo

| Step | You’re done when |
| --- | --- |
| 1. [Install the host](install.md) | You can sign in on the host and have reviewed the default permissions. |
| 2. [Flash the firmware](firmware.md) | The upload succeeds with the host’s CA and USB serial shows the setup password. |
| 3. [Pair and connect](network.md) | The LED turns green and a short test appears in the debug log. |
| 4. [Choose a model](providers.md) | A new question gets a spoken reply. |

You can verify recording and transcription before choosing a model. You need a configured reply provider for answers, memory requests and voice tools.

## Talk through the Echo

When the light is **green**, press and release the front button once. Wait for **red** before you speak. Pause for about 2½ seconds or tap again to send. If you need longer pauses, hold the button down while you speak and release it to send. See [button controls](firmware.md) and [light colors](network.md).

| Try saying | What to expect |
| --- | --- |
| “What does the cyan light mean?” | Franki can look up these guides. Cyan means the Echo is playing audio. You can interrupt a grumble. Wait for spoken replies to finish. |
| “Run the date command.” | With computer tools enabled, Franki can run `date` immediately. |
| “Count the files in my home folder in the background.” | Wait for a task number before starting another question. Ask “What are you working on?” for progress. |
| “Remember that I prefer green tea.” | With memory sharing on, ask “What tea do I prefer?” in a later conversation. |

If Franki asks for confirmation, let her finish the prompt. Make a new recording saying **“Yes”** to approve that action or **“Cancel”** to decline. Follow the countdown and outcome in **Debug log → Confirmations**.

## Learn more

- [Security and confirmations](security.md) explains who can give commands, what crosses the network and how to revoke access.
- [Computer and MCP tools](tools.md) covers grumbles, background tasks, file access, commands and how to connect an external MCP server.
- [Web research](web.md) covers direct sources, search providers and optional browser rendering.
- [Memory](memory.md) explains recent context, searching the local archive, saved notes and forgetting.

## Maintain the host

- [Logs and troubleshooting](troubleshooting.md) helps with an amber LED, missing replies, timing and failed actions.
- [Storage and recovery](operations.md) covers retention, updates, backups and lost keys.
- [Development](development.md) covers the source tree, tests and private files to keep out of Git.

These guides ship with the server. The **Documentation** link opens a separate tab so your signed-in page stays open. Links to vendor manuals require internet access.
