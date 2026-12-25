# Get started with Franki

The ATOM Echo streams your voice to your Linux computer. Franki transcribes it locally, sends text to your chosen reply model and speaks the answer through the Echo.

> **Before you pair**, read [what the Echo can access](security.md). Anyone who can use it can issue requests. The encrypted receiver needs [firmware built with this installation’s CA](firmware.md).

## Set up a new Echo

| Step | You’re done when |
| --- | --- |
| 1. [Install the host](install.md) | You can sign in on the host and have reviewed the default permissions. |
| 2. [Flash the firmware](firmware.md) | The upload succeeds with the host’s CA and USB serial shows the setup password. |
| 3. [Pair and connect](network.md) | The LED turns green and a short test appears in the debug log. |
| 4. [Choose a model](providers.md) | A new question gets a spoken reply. |

You can verify recording and transcription before choosing a model. You need a configured reply provider for answers, memory requests and voice tools.

## Talk to Franki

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
