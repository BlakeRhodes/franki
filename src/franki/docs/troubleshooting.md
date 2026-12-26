# Logs and troubleshooting

Start at **Debug log** on the signed-in host. Select **Latest request** to follow new recordings, or pick a specific request by time, ID and transcript. **All requests** shows concurrent work together with security events. Try a short question with no sensitive details.

## Read the console

The newest lines are at the bottom. **Live** checks about once a second while the log is visible. Several events can arrive in one update. The log sorts them by when they happened, including fractions of a millisecond that the display rounds down. Scroll up, select text or press **Live** to pause. Press **Paused** to resume at the latest page. **Wrap** switches line wrapping. **Copy** includes matching lines, including private transcripts and replies. It omits the temporary line with live approval details.

- **INFO+** shows the normal flow, warnings and errors. Choose **WARN+** or **ERROR** to narrow it down. **DEBUG+** adds stage times.
- **Older** and **Newer** page through 20 recordings at a time. The newest page also includes up to 50 security events. Select **Security** to see these alone.
- Choose **Tools and sources** to see available tools, numbered calls, source lookups and outcomes. Match a start and completion by recording ID and call number. A denied call never ran. A confirmation request waits for a separate voice reply. Retries and startup recovery have no tools.
- Choose **Web research** for the web mode, [source names, fallback and result counts](web.md). Listing available sources makes no lookup. A model round with zero tool calls can follow an earlier round that used tools. Check the whole request.
- Choose **Agent and working sounds** for task starts, plan counts, checks, pauses and background announcements. **DEBUG+** includes working sound clips. If Franki is silent, open **Franki configuration → Working sounds** and try **Preview in browser** or **Preview on Echo** while idle. Check the volume, initial delay and [firmware](firmware.md). Quick replies skip grumbling.
- Choose **Confirmations** to follow requests, playback, unclear replies, approvals, cancellations, expiries and outcomes. The highlighted `franki.confirm` line shows details while a decision is pending. When the action ends, the history keeps its status without the private arguments.
- Choose **Context** to inspect the history selected for a conversation. The `franki.context` line shows recent exchanges, older topic history, tool summaries, archive matches and estimated history tokens. At **DEBUG+** the latest 12 included recording IDs are listed newest first, along with any retrieved memory IDs. Compare them with the bracketed IDs and the [Memory tab](memory.md).
- Times use the browser’s time zone. Older recordings may lack precise timings. A **Reply summary** at the response time means the call time is unknown. A retry replaces the previous attempt’s timing. Franki keeps up to 512 events per attempt and flags any truncation.
- **Security** and **Confirmations** show recent activity across requests. Their IDs identify device sessions, which can span multiple recordings.

## Find the stopping point

| Last observation | What to check |
| --- | --- |
| Host page unavailable | Check the receiver terminal for startup errors. Open the printed loopback URL on the same computer. Check for another process using either port. |
| Sign-in fails | Use the admin key from the running instance’s data directory. After ten failed attempts wait one minute. See [recovery](operations.md). |
| Upload fails or the board is missing | Try a known USB data cable, close the monitor, recheck the port and [Linux USB permissions](firmware.md). |
| Setup network missing | Hold the front button during reset. Check the 115200-baud monitor. The portal lasts five minutes. |
| Amber LED, no connection | Give the board time to synchronize. Compare the Echo IP from USB with the startup line. Check the host interface, port, firewall order and pairing key. Review [pairing](network.md). |
| Waiting for clock sync | Check DNS, outbound UDP 123, the time server in the portal and the [CA lifetime](operations.md). Use a local NTP server on an isolated network. |
| TLS 1.3 failed | Check both clocks and the server certificate expiry. Compare the build CA fingerprint with **ATOM Echo setup**. Rebuild with the same public CA if different. Both host and board must support TLS 1.3. [Flash the new firmware](firmware.md) if the board still uses TLS 1.2. |
| Blue or red without a capture | Wait for red before speaking. After a tap, pause or tap again to send. After a hold, release to send. A broken connection discards an incomplete recording. Check storage, queue counts and security events. |
| `franki.receiver` only | First-use downloads and loading take time. Check the terminal and model verification below. Listen to the matching WAV privately to check capture quality. |
| `not_configured` or a provider error | Check [model selection](providers.md), key, account access or Ollama availability. Refresh installed models. Check that the model supports the required tools and structured output. |
| `franki.response` completed but no sound | Check `franki.speech`. For a fresh recording, check Piper assets and the originating browser tab or [Echo connection](network.md). Browser retries have no audio. A newer recording can supersede a pending reply. |
| A tool is missing or denied | Check [computer access](tools.md), provider sharing and external grants. Check audit availability and disk space. Try a fresh voice request. |
| A shell command fails to write a file | Ask Franki to run `whoami`, `pwd` and `ls -ld` on the relevant folder. Check the account’s permissions, mount options and free space. Check the target before retrying in case a command partially succeeded. |
| Franki misses a follow-up | Check **Debug log → Context** for the earlier recording, the history budget and any search warning. Review memory and file sharing. If a target is unclear, cancel and give the exact file path. |

## Browser voice

- **Talk is unavailable.** Open [Franki](http://127.0.0.1:8766/) on the host and sign in. Finish any exchange on the Echo. If another tab owns voice, close it before trying again.
- **No microphone input.** Allow [microphone access](https://developer.mozilla.org/en-US/docs/Web/API/MediaDevices/getUserMedia) and use a browser with Web Audio support. Check the input device in the browser and operating system. Wait for **Listening…** and watch the level meter. Keep this tab visible while recording.
- **No sound.** Try **Franki configuration → Working sounds → Preview in browser**. This tests output without a microphone, model or Echo. If silent, check tab muting, volume and the selected output device. If the preview works, ask a fresh question and keep the tab open for playback. The first question may take longer while Whisper and Piper load.

## Why did the Echo stop listening?

If recording ends as soon as you let go, check **ATOM Echo setup** for [tap to talk](firmware.md) support. Release in less than 0.8 seconds for a tap. Older firmware and receivers require holding the button. For a tapped recording, look under **Debug log → Recordings** for a `franki.receiver` line.

| Tap to talk message | What happened |
| --- | --- |
| Pause after speech | Franki heard about 2½ seconds of quiet. Hold the button to speak through longer pauses. |
| No speech detected | The first six seconds passed without detected speech. Wait for red, then speak clearly near the Echo. |
| Stopped on Echo | The Echo ended the recording, for example after a second tap or at the 29-second limit. |
| automatic stop unavailable | Speech detection failed. Tap again while red to send, or use hold-to-talk for the next recording. |

If background voices keep the light red, tap again to send. The separate `franki.stt` status `no_speech` means transcription produced no usable text. A silent tap cannot approve or decline an action.

## Why didn’t Franki accept my confirmation?

Open **Debug log → Confirmations**. Clear the text filter, choose **INFO+** and return to **Live**. The highlighted line appears while an action is pending. Reply by voice on the same Echo or browser tab and check the outcome in the log.

- A message to wait for the Echo or the same browser tab to finish speaking means the prompt is still playing or awaiting playback. Once you see **Awaiting confirmation**, make a fresh recording saying “Yes” or “Cancel”.
- If Franki asks again, listen to the prompt and reply within the original 60 seconds. Tap again after speaking to send sooner. The time includes transcription and validation.
- An expired request, a changed target or an interrupted connection requires a fresh request. Check the outcome before repeating an action. See [spoken approval](security.md).

## Where did my task go?

A new recording can interrupt a foreground request, even during a grumble. Check **Debug log → Agent and working sounds** for **Working in the background** and a task number. Ask “List my tasks” after reconnecting. If the task is paused, follow the [resume instructions](tools.md). Check any file changes before starting over.

## What does Retry latest do?

**Retry latest** targets the host’s newest recording, even if you selected a different request in the log. Return to **Live**, check **Latest request** and verify the transcript before retrying. The recording needs a completed transcript, a configured model, no pending reply for that recording and no pending confirmation.

A retry can incur provider charges and replace the saved reply and timings. It skips tools and earlier conversation context. It cannot resume a task or approve an action.

For a browser recording, the new reply appears in the log. Speech shows `offline` because the retry has no authenticated destination. It will not play in the browser or on the Echo. Make a fresh recording to test playback.

## Check model files

```sh
uv run --no-sync python -m franki.assets
```

Franki checks pinned sizes and SHA-256 digests. If a named asset fails verification, stop the receiver, set aside that specific cached file privately and rerun the command with internet access. Restart when verification succeeds. See [custom data directories](operations.md).

## Measure latency

In `franki.speech`, **firstAudio** is the time in milliseconds from the host receiving the end of a fresh recording until the first playback acknowledgement. It approximates playback start. Retries measure from the new attempt. **playback** includes speaking time.

At **DEBUG+**, compare queue waits, transcription, topic selection, MCP discovery, generation, synthesis and audio delivery. Model and tool calls are included in generation. First-use model loading is included in transcription or synthesis. Avoid adding substeps to their parents. Compare a cold start with a few similar follow-up requests.

The latest attempt’s `.timing.json` stores elapsed seconds, stage counts, milestones and model metadata. Missing acknowledgements are not successful playback. An unanswered or interrupted provider call can already have incurred charges.

## Limits that can delay work

- Per rolling minute the configured Echo can make 12 connection attempts and five failed authentications. It shares 12 recording starts with the browser. Reconnecting does not reset these limits.
- Transcription, response and speech each queue up to eight jobs. Check the storage and queue line below the console.
- Check [Task resource limits](providers.md). The default foreground budget is eight model requests, twelve tool attempts and 180 active seconds. Background work starts with 32 requests and 48 attempts and can grow to 128 requests and 256 attempts within an hour. Each command also has its own timeout.
- In **Debug log → Agent and working sounds**, find **Model requests**. Each fraction shows usage against the current allowance. The maximum, reported input and output tokens, active seconds, promotion, extensions, stalls, recovery attempts and stop reason follow. Zero tokens can mean the provider omitted usage. A busy background queue or repeated results can prevent an increase.
- **Paused** with a task number and resume instructions means Franki saved progress. [Resume by number](tools.md) after checking the summary. **Partial** means Franki could not establish a safe resume. Check for interrupted changes, missing original requests, disabled memory sharing or local storage problems. If the provider cannot summarize or time runs out, Franki uses local observations. Avoid repeating uncertain changes.
- Up to eight external servers are supported. Discovery allows eight pages, 128 tools and 512 KiB of catalog data per server, with 256 tools total. MCP streams are limited to 1 MiB and provider tool results to 128 KiB. Request smaller pages.
- Admin configuration requests have a 512 KiB limit. Shorten large prompts and retry.
