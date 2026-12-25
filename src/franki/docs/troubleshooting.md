# Logs and troubleshooting

Start at **Debug log** on the signed-in host. Follow a single recording by typing the bracketed ID into the filter. Try a short question with no sensitive details.

## Read the console

The newest lines are at the bottom. **Live** checks every three seconds. Scroll up, select text or press **Live** to pause. Press **Paused** to resume at the latest page. **Wrap** switches line wrapping. **Copy** includes matching lines, including private transcripts and replies. It omits the temporary line with live approval details.

- **INFO+** shows the normal flow, warnings and errors. Choose **WARN+** or **ERROR** to narrow it down. **DEBUG+** adds stage times.
- **Older** and **Newer** page through 20 recordings at a time. The newest page also includes up to 50 security events. Select **Security** to see these alone.
- Choose **Agent and working sounds** for task starts, plan counts, checks, pauses and background announcements. **DEBUG+** includes working sound clips. If Franki is silent, try **Franki configuration → Working sounds → Preview on Echo** while idle. Check the volume, initial delay and [firmware](firmware.md). Quick replies skip grumbling.
- Choose **Confirmations** to follow requests, playback, unclear replies, approvals, cancellations, expiries and outcomes. The highlighted `franki.confirm` line shows details while a decision is pending. When the action ends, the history keeps its status without the private arguments.
- Choose **Context** to inspect what went into each model request. The `franki.context` line shows recent exchanges, older topic history, tool summaries, archive matches and estimated history tokens. At **DEBUG+** the latest 12 recording IDs are listed newest first, along with any retrieved memory IDs. Compare them with the bracketed IDs and the [Memory tab](memory.md).
- Times use the browser’s time zone. The console reconstructs events from saved data. Missing stage times fall back to an earlier milestone or capture time. Tool summaries use the response time. IDs abbreviate recording or session identifiers.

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
| The microphone stops when I let go | Check **ATOM Echo setup** for [tap to talk](firmware.md) support. Release within 0.8 seconds for a tap. Older firmware and receivers require holding the button. |
| Recording stops mid-sentence or stays red | A pause of about 2½ seconds can end a tapped recording. Hold the button for long pauses. If background voices keep the microphone active, tap again to send. **Debug log → Recordings** shows the stop reason under `franki.receiver`. |
| `franki.stt` reports `no_speech` | Silence detection found no usable speech. Try a clear English sentence closer to the microphone. |
| `not_configured` or a provider error | Check [model selection](providers.md), key, account access or Ollama availability. Refresh installed models. Check that the model supports the required tools and structured output. |
| `franki.response` completed but no sound | Check `franki.speech`. Verify Piper assets, Echo connection and [firmware](firmware.md). A newer recording can supersede a pending reply. |
| A tool is missing or denied | Check [computer access](tools.md), provider sharing and external grants. Check audit availability and disk space. Try a fresh button recording. |
| A shell command fails to write a file | Ask Franki to run `whoami`, `pwd` and `ls -ld` on the relevant folder. Check the account’s permissions, mount options and free space. Check the target before retrying in case a command partially succeeded. |
| Franki misses a follow-up | Check **Debug log → Context** for the earlier recording, the history budget and any search warning. Review memory and file sharing. If a target is unclear, cancel and give the exact file path. |
| A confirmation fails | Check **Debug log → Confirmations**. After playback finishes, say “Yes” to approve or “Cancel” to stop. If Franki asks again, reply within the original 60 seconds. A changed target, disconnect, new settings or timeout can invalidate the proposal. [Review the rules](security.md). |

**Retry latest** is available while live for a completed transcript when the latest response is idle and no confirmation is pending. It can incur provider charges and has no tool access. Check actual file or external state before repeating an action. Playback does not automatically resume on reconnect.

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

- Per rolling minute the configured Echo can make 12 connection attempts, five failed authentications and 12 recording starts. Reconnecting does not reset these limits.
- Transcription, response and speech each queue up to eight jobs. Check the storage and queue line below the console.
- Foreground turns have up to eight provider requests, twelve tool attempts and a 180-second response deadline. [Background tasks](tools.md) can use up to 32 provider requests, 48 tool attempts and an hour per run. A command has its own timeout. Malformed or truncated model replies can cause errors.
- Up to eight external servers are supported. Discovery allows eight pages, 128 tools and 512 KiB of catalog data per server, with 256 tools total. MCP streams are limited to 1 MiB and provider tool results to 128 KiB. Request smaller pages.
- Admin configuration requests have a 512 KiB limit. Shorten large prompts and retry.
