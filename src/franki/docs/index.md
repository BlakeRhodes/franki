# Get started with franki

[Install the host](install.md) and sign in at [franki](http://127.0.0.1:8766/) on the Linux computer. You can also [connect a phone over WireGuard](install.md) or use an original M5Stack ATOM Echo. They share the same settings, [memory archive](memory.md) and tool permissions.

> **Review [security and confirmations](security.md) before your first request.** Computer tools start enabled. Anyone using the signed-in browser or paired Echo can request commands with the Linux account’s permissions. Some commands run immediately. To disable the shell, clear **franki configuration → Memory & MCP tools → Enable computer tools**.

## Chat in the browser

[Choose a model](providers.md), then open **Chat**. Type “What is two plus two?” and press **Enter** or **Send**. Use **Shift+Enter** for a new line. Try “And double that?” for a follow-up. Written replies appear in this tab. Chat needs no microphone and plays no audio.

Each tab starts with an empty Chat. With [memory sharing](providers.md) on, messages stay in the same conversation even when you change subjects. To continue earlier work, select a conversation in the **Saved chats** sidebar. Use the panel icon to hide or show it. On narrow screens the list starts hidden and closes after selection.

**New chat** clears the visible messages and starts a fresh conversation on your next send. [Memory](memory.md) can still supply learned knowledge and search past discussions when asked. Reloading or signing out clears the view. Find saved exchanges under **Memory → Conversations**.

To check system resources, launch a server, open a file or stop a running program, see [Processes and desktop](processes.md).

Choose [Run in background](memory.md#background-tasks) to keep working after you leave. Finish a foreground request before switching between chat and voice. **Stop** interrupts a chat request. A command already running may finish. For [actions that need approval](security.md), review the details and choose **Approve** or **Cancel** in the same chat within 60 seconds.

Open [Skills](skills.md) or ask “Find skills for CSV” in Chat. New skills start **Unreviewed** and inactive. To try one by name, choose **Review → Restricted → Save permissions** under **Installed**. Leave the extra permissions unchecked for a first run.

## Make your first recording

Choose one input and ask “What is two plus two?” You can check the microphone and local transcription before you [choose a reply model](providers.md).

| Input | Get ready | Start speaking |
| --- | --- | --- |
| Browser on the host | Sign in and tap **Talk** in the header. Allow microphone access. | Wait for **Listening…** and check the level meter as you speak. |
| ATOM Echo | [Flash the firmware](firmware.md), then [pair and connect](network.md). | When the light is green, tap the front button. Wait for red. |

Pause for about 2½ seconds to send. To finish sooner, tap **Send** in the browser or press the Echo button again. For longer pauses, hold the control down for at least 0.8 seconds and release when you finish speaking. franki sends the recording automatically after three minutes by default.

To change the maximum prompt length, open **franki configuration → Voice recording**. Choose a whole number of seconds or minutes from one second to ten minutes, then select **Save recording limit**. The next recording uses the new limit. Both Talk and the Echo use it. An Echo with the old 29-second timer needs a [firmware update](firmware.md). The pause detection and 60-second approval deadline stay the same.

With memory sharing on, Talk and Echo share a [voice conversation](memory.md) across subjects. Say “Start a new conversation” to reset it. After 30 minutes without voice input, the next voice message starts fresh. A shorter archive timeout takes precedence.

Open **Debug log**, select **Latest request** and follow the same recording ID from top to bottom.

1. `franki.receiver` shows that the host received the recording.
2. `franki.stt` shows what Whisper heard. If you see `not_configured` at the reply stage, choose a model, save and ask again.
3. `franki.response` shows the written reply. Check `franki.speech` for playback on the device you used.

If a step is missing, [find the stopping point](troubleshooting.md). For help by voice, try “Check your documentation for the Echo light colors.”

## Talk in the browser

Use **Talk** from any section, or focus it and use Space or Enter. **Cancel**, Escape or hiding the tab discards an active recording. You can switch sections within franki while recording. Keep the tab open after sending to hear the reply. Closing it interrupts the current request.

One browser voice connection and one Echo can stay connected. Finish the current exchange on one before using the other. Tap during a wordless working sound to interrupt and start again. Wait for spoken replies to finish.

If franki asks for [approval](security.md), check **Debug log → Confirmations**. After the prompt finishes, make a new recording saying “Yes” or “Cancel” in the same browser tab or on the same Echo.

## Find a setting

Ask “What’s my recording limit?” to check the live value. Try “Set my recording limit to five minutes” to change it for Talk and Echo. The [settings guide](settings.md) explains which changes take effect immediately, which require approval and what the reply model can see.

For manual changes, open **franki configuration** in the signed-in browser. Use the menu above the form on narrow screens.

| Section | What you can change |
| --- | --- |
| [Model & character](providers.md) | Choose a provider and matching reply model together. Edit franki’s prompt. |
| [Conversation & memory](memory.md) | Set the inactivity period before chats are archived. |
| [Semantic search](memory.md) | Configure an embedding server, authorize historical indexing and rebuild the index. |
| [Provider privacy](providers.md) | Control sharing of memory, file contents and command results. All three start enabled. Use **Save settings** for this section and the model. |
| Voice recording | Set the maximum length of a spoken prompt for Talk and the Echo. |
| [Working sounds](tools.md) | Adjust the delay, frequency and volume of grumbles. These changes save automatically. **Preview in browser** works without a microphone or Echo. |
| [Storage and retention](operations.md) | Set the recording storage limit and choose when data expires. Zero days keeps a category indefinitely. |
| [Feature flags](development.md) | Choose how franki handles computer operations and selects tools. |
| [Memory & MCP tools](tools.md) | Switch computer access on or off, connect external servers, review permissions and configure [web search](web-search.md). Use the separate **Memory** tab to search the archive. |

For backups and upgrades, see [storage and recovery](operations.md). For the source map and test commands, see [development](development.md).

Open **Documentation** in another tab to read it offline without signing in. External links require internet access.
