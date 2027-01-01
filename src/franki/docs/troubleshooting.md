# Logs and troubleshooting

Start at **Debug log** in the signed-in browser. Select **Latest request** to follow new messages and recordings, or pick a specific request by time, ID and text. **All requests** shows concurrent work together with security events. Try a short question with no sensitive details.

## Read the console

The newest lines are at the bottom. **Live** checks about once a second while the log is visible. Several events can arrive in one update. The log sorts them by when they happened, including fractions of a millisecond that the display rounds down. Scroll up, select text or press **Live** to pause. Press **Paused** to resume at the latest page. **Wrap** switches line wrapping. **Copy** includes matching lines, including private chat messages, transcripts and replies. It omits the temporary line with live approval details.

- **INFO+** shows the normal flow, warnings and errors. Choose **WARN+** or **ERROR** to narrow it down. **DEBUG+** adds stage times.
- **Older** and **Newer** page through 20 requests at a time. The newest page also includes up to 50 security events. Select **Security** to see these alone.
- Choose **Model and tool calls** to follow numbered requests, including replies and reply repairs. A start line appears before a result is available. Match the request ID and call number to the outcome and duration. Voice detection, transcription and speech synthesis also appear here. The model usage total counts language model calls.
- Choose **Tools** to see available tools, numbered calls and outcomes. Match a start and completion by request ID and call number. A denied call never ran. For a confirmation, use the buttons in the originating chat or reply by voice on the original device. Retries and startup recovery have no tools.
- For an external lookup, check the entire request for a successful call to that server. Tool discovery lists available actions. The final model reply can have zero tool calls even when an earlier step used a tool.
- Choose **Agent and working sounds** for request starts, checks and interruptions. **DEBUG+** includes working sound clips. If working sounds are missing during a voice request, open **franki configuration → Working sounds** and try **Preview in browser** or **Preview on Echo** while idle. Check the volume, initial delay and [firmware](firmware.md). Quick replies skip grumbling.
- Choose **Confirmations** to follow requests, playback, unclear replies, approvals, cancellations, expiries and outcomes. The highlighted `franki.confirm` line shows details while a decision is pending. When the action ends, the history keeps its status without the private arguments.
- Choose **Context** to inspect the history selected for a conversation. The `franki.context` line shows the conversation ID prefix, voice and archive timeouts, recent exchanges, tool summaries, knowledge matches and estimated history tokens. Explicit searches for previous discussions appear under **Tools**. At **DEBUG+** the latest 12 included request IDs are listed newest first, along with any retrieved memory IDs. Compare them with the bracketed IDs and the [Memory tab](memory.md).
- Times use the browser’s time zone. Older recordings may lack precise timings. A **Reply summary** at the response time means the call time is unknown. A retry replaces the previous attempt’s timing. New attempts have no event count limit. The log flags older histories that were truncated. [Response retention](operations.md) still applies.
- **Security** and **Confirmations** show recent activity across requests. Their IDs identify connections, which can span multiple requests.

## An external edit did not save

Check **Debug log** for the write and a separate verification event. A successful lookup, approval or completed tool call alone cannot establish that the requested values were saved. Look under **Agent and working sounds** for task transitions. A blocked section edit with `missing_section_read` means franki needs a read of that exact section. Reading the whole document is insufficient. A `proposal_mismatch` means the proposed original text differed from the read result. Only a server response can establish that the server rejected a stale edit.

- **Target not verified** — give the full path or record ID and a unique section. Check the integration's read-only tools and permissions.
- **Target changed** — read the latest version and review a fresh proposal.
- **Unverified or timed out** — the write may have taken effect. Say “check again” in the same conversation. Check the original service directly if the result remains uncertain.

See [editing existing records and documents](tools.md) for supported tools.

## Find the stopping point

| Last observation | What to check |
| --- | --- |
| Host page unavailable | Check the receiver terminal for startup errors. Open the printed loopback URL on the same computer. Check for another process using either port. |
| Keycloak accepts my password but franki denies access | Check [the client role](install.md#assign-the-franki-admin-role-in-keycloak) under **Role mapping**. For the documented setup, look for `admin` on client `franki`. If assigned, verify the ID token mapper includes it in the `roles` array. Start a fresh sign-in. |
| Sign-in fails or expires | Use the registered address, allow tab storage and finish in the same tab within five minutes. In key mode use the running instance’s admin key. After ten failed attempts wait one minute. See [recovery](operations.md). |
| Upload fails or the board is missing | Try a known USB data cable, close the monitor, recheck the port and [Linux USB permissions](firmware.md). |
| Setup network missing | Hold the front button during reset. Check the 115200-baud monitor. The portal lasts five minutes. |
| Amber LED, no connection | Give the board time to synchronize. Compare the Echo IP from USB with the startup line. Check the host interface, port, firewall order and pairing key. Review [pairing](network.md). |
| Waiting for clock sync | Check DNS, outbound UDP 123, the time server in the portal and the [CA lifetime](operations.md). Use a local NTP server on an isolated network. |
| TLS 1.3 failed | Check both clocks and the server certificate expiry. Compare the build CA fingerprint with **ATOM Echo setup**. Rebuild with the same public CA if different. Both host and board must support TLS 1.3. [Flash the new firmware](firmware.md) if the board still uses TLS 1.2. |
| Blue or red without a capture | Wait for red before speaking. After a tap, pause or tap again to send. After a hold, release to send. A broken connection discards an incomplete recording. Check storage, queue counts and security events. |
| `franki.receiver` only | First-use downloads and loading take time. Check the terminal and model verification below. Listen to the matching WAV privately to check capture quality. |
| `not_configured` or a provider error | Check [model selection](providers.md), key, account access or Ollama availability. Refresh installed models. Check that the model supports the required tools and structured output. |
| `franki.response` completed but no sound | Chat replies are silent. For a fresh recording, check `franki.speech`, Piper assets and the originating browser tab or [Echo connection](network.md). Browser retries have no audio. A newer recording can supersede a pending reply. |
| A tool is missing or denied | Check [computer access](tools.md), provider sharing and external grants. Check audit availability and disk space. Try a fresh request. |
| A shell command fails to write a file | Ask franki to run `whoami`, `pwd` and `ls -ld` on the relevant folder. Check the account’s permissions, mount options and free space. Check the target before retrying in case a command partially succeeded. |
| franki misses a follow-up | Check **Debug log → Context** for the earlier request, the history budget and any search warning. Review memory and file sharing. If a target is unclear, cancel and give the exact file path. |

## Troubleshoot browser chat

- **No reply.** Check the saved [reply model](providers.md). Under **Debug log → Chat and recordings**, find `franki.chat` and look for `franki.response` with the same ID. Chat skips transcription, working sounds and speech. If the connection closed, check for completed actions before sending again.
- **franki is busy.** Finish the current request or approval first. **Stop** interrupts a chat request. Commands already running can finish.
- **Saved chats missing.** Check [memory sharing](memory.md). The left panel starts hidden on narrow screens. Open it with the panel icon. Finish any request or approval before switching chats.
- **Conversation unavailable.** Hide and reopen the panel to refresh it. Archived chats remain in **Memory**. Choose **New chat** to start fresh.
- **Messages disappeared.** Reloading, signing out or starting a new chat clears the view. Look under **Memory → Conversations** for saved exchanges.

## Skill inactive or suspended

Open **Skills → Review**. Check [trust, file changes and permissions](skills.md). Skill use also needs file sharing under **Provider privacy**.

## Settings change failed

- **Wrong value.** Ask for the current setting. Check **Debug log → Tools** for `settings.get`. A documentation lookup gives instructions. A browser form may still show an unsaved edit.
- **Change pending or expired.** [Approve](settings.md) in the original Chat tab or on the same voice device within 60 seconds. If the configuration changed, read back the current value before asking again.
- **Provider switch rejected.** Specify a different model with the provider. Check the OpenAI list or load installed Ollama models. If replies stopped after saving, restore a working pair under [Model & character](providers.md) and check the key or server address.

## Browser voice

- **Talk is unavailable.** Open [franki](http://127.0.0.1:8766/) on the host and sign in. Finish any exchange in Chat or on the Echo. If another tab owns voice, close it before trying again.
- **No microphone input.** Allow [microphone access](https://developer.mozilla.org/en-US/docs/Web/API/MediaDevices/getUserMedia) and use a browser with Web Audio support. Check the input device in the browser and operating system. Wait for **Listening…** and watch the level meter. Keep this tab visible while recording.
- **No sound.** Try **franki configuration → Working sounds → Preview in browser**. This tests output without a microphone, model or Echo. If silent, check tab muting, volume and the selected output device. If the preview works, ask a fresh question and keep the tab open for playback. The first question may take longer while Whisper and Piper load.

## Why did the Echo stop listening?

If recording ends as soon as you let go, check **ATOM Echo setup** for [tap to talk](firmware.md) support. Release in less than 0.8 seconds for a tap. Older firmware and receivers require holding the button. For a tapped recording, look under **Debug log → Chat and recordings** for a `franki.receiver` line.

| Tap to talk message | What happened |
| --- | --- |
| Pause after speech | franki heard about 2½ seconds of quiet. Hold the button to speak through longer pauses. |
| No speech detected | The first six seconds passed without detected speech. Wait for red, then speak clearly near the Echo. |
| Stopped on Echo | The Echo ended the recording, for example after a second tap or at the configured recording limit. |
| automatic stop unavailable | Speech detection failed. Tap again while red to send, or use hold-to-talk for the next recording. |

Check **franki configuration → Voice recording** if a long question gets cut off. The default is three minutes. If only the Echo stops at 29 seconds, [update its firmware](firmware.md).

If background voices keep the light red, tap again to send. The separate `franki.stt` status `no_speech` means transcription produced no usable text. A silent tap cannot approve or decline an action.

## Why didn’t franki accept my confirmation?

Open **Debug log → Confirmations**. Clear the text filter, choose **INFO+** and return to **Live**. The highlighted line appears while an action is pending. For Chat, use **Approve** or **Cancel** in the original tab within 60 seconds. For a voice request, reply by voice on the same Echo or browser tab. Check the outcome in the log.

- A message to wait for the Echo or the same browser tab to finish speaking means the prompt is still playing or awaiting playback. Once you see **Awaiting confirmation**, make a fresh recording saying “Yes” or “Cancel”.
- If franki asks again, listen to the prompt and reply within the original 60 seconds. Tap again after speaking to send sooner. The time includes transcription and validation.
- An expired request, a changed target or an interrupted connection requires a fresh request. Check the outcome before repeating an action. See [approval rules](security.md).

## What does Retry latest recording do?

**Retry latest recording** targets the host’s newest voice recording, even if **Latest request** shows a chat message. Check the recording ID in the confirmation dialog before retrying. The recording needs a completed transcript, a configured model, no pending reply for that recording and no pending confirmation.

To repeat a chat request, send it again in Chat. A new message can use tools. Check for completed actions before repeating a request.

A recording retry can incur provider charges and replace the saved reply and timings. It skips tools and earlier conversation context. It cannot approve an action.

For a browser recording, the new reply appears in the log. Speech shows `offline` because the retry has no authenticated destination. It will not play in the browser or on the Echo. Make a fresh recording to test playback.

## Check model files

```sh
uv run --no-sync python -m franki.assets
```

franki checks pinned sizes and SHA-256 digests. If a named asset fails verification, stop the receiver, set aside that specific cached file privately and rerun the command with internet access. Restart when verification succeeds. See [custom data directories](operations.md).

## Measure latency

For Chat, **DEBUG+** shows the time from message receipt to reply. For voice, **firstAudio** in `franki.speech` is the time in milliseconds from the host receiving the end of a fresh recording until the first playback acknowledgement. It approximates playback start. Retries measure from the new attempt. **playback** includes speaking time.

At **DEBUG+**, compare queue waits, transcription, context loading, MCP discovery, generation, synthesis and audio delivery. Model and tool calls are included in generation. First-use model loading is included in transcription or synthesis. Avoid adding substeps to their parents. Compare a cold start with a few similar follow-up requests.

The latest attempt’s `.timing.json` stores elapsed seconds, stage counts, milestones and model metadata. The matching `.events.jsonl` records events as they happen. Missing acknowledgements are not successful playback. An unanswered or interrupted provider call can already have incurred charges.

## Limits that can delay work

- Per rolling minute the configured Echo can make 12 connection attempts and five failed authentications. The host shares a limit of 12 requests per minute across Echo and browser recording starts, chat messages and chat approval decisions. Reconnecting does not reset these limits.
- Transcription, response and speech each queue up to eight jobs. Check the storage and queue line below the console.
- Individual commands and tool calls have timeouts. Under **Debug log → Agent and working sounds**, check model requests, tool attempts, elapsed time and the outcome. Providers can omit usage information.
- Up to eight external servers are supported. Discovery allows eight pages, 128 tools and 512 KiB of catalog data per server, with 256 tools total. MCP streams are limited to 1 MiB and provider tool results to 128 KiB. Request smaller pages.
- Chat accepts up to 8,192 characters per message. Admin configuration requests have a 512 KiB limit. Shorten large prompts and retry.
