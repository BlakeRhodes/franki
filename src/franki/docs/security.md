# Security and confirmations

Treat both a signed-in browser and the paired Echo as controllers for your Linux account. **franki trusts the device. It cannot identify the person speaking.** Someone using the Echo can send requests, hear replies and approve actions. Place it where only trusted people can operate it.

## Before the first request

- If you use an Echo, keep it and the host on a network you control. [Restrict the firewall and reserve both addresses](network.md) before opening the audio listener.
- Run franki as a regular user. The shell inherits that account’s permissions, including access to hidden files, account credentials, desktop services and the network. A dedicated Linux account can limit this access.
- Under **franki configuration → Memory & MCP tools**, clear **Enable computer tools** if you only need conversations. It starts enabled.
- Review [provider sharing](providers.md) and [retention](operations.md). All three sharing options start enabled and retention defaults to indefinite.
- Keep serial output, log exports, recordings, backups and the entire data directory private. Use a private terminal for keys.

## Connections and credentials

| Where | What it does | Who should reach it |
| --- | --- | --- |
| `127.0.0.1:8766` | Admin page, chat, browser voice and documentation | A browser on the host |
| `https://VPN-IP:8766` | Optional [WireGuard browser](install.md) with the same admin permissions | One configured tunnel peer |
| `wss://HOST:8765/audio` | Encrypted microphone, playback, button events and pairing credentials | One reserved Echo IP with the correct pairing key |
| `http://192.168.4.1/` | Temporary device setup portal | A device joined to the password-protected franki-Echo network |
| Outbound requests | Model downloads, reply provider, MCP services and any network activity of shell commands | Review the commands and services you trust |

The Echo authenticates the host against the private CA provisioned over USB. The certificate name is `franki.home.arpa` regardless of the configured destination IP. No DNS record for that name is required. The device checks the certificate chain, name and validity dates before sending the pairing key. The host checks the Echo IP and key. No plaintext fallback is available.

The audio receiver requires **TLS 1.3**. The Echo checks the negotiated version before sending the WebSocket upgrade request with its pairing key. Older TLS 1.2 firmware needs a [USB upgrade](firmware.md). Check **ATOM Echo setup** for the active connection’s TLS version. See [Espressif’s mbedTLS configuration](https://docs.espressif.com/projects/esp-idf/en/stable/esp32/api-reference/protocols/mbedtls.html).

Time checks rely on the host clock and the Echo’s NTP source. The default public time service requires internet access. For an isolated LAN choose a trustworthy local time source in the setup portal. Standard NTP does not authenticate the time. An incorrect clock can affect certificate acceptance.

TLS covers the Echo audio connection. The setup portal still uses HTTP on its temporary Wi-Fi network, and the admin page uses HTTP on loopback. Prefer [USB key provisioning](firmware.md). Protect physical access to the device, USB cable and host. A person with the board can reset or reprogram it. The Echo stores its pairing key across reboots.

The admin page checks the allowed peer, host and browser origin. The sign-in page, its assets and the documentation are readable before login on each enabled browser listener. Status, recordings, settings, key reveal and changes require a session. Sessions are tab-local, last 30 minutes and end on reload, sign-out or restart. Changes require an additional request token.

With [OpenID Connect](install.md#configure-openid-connect-on-the-host), franki checks the ID token and looks for the configured `required_role` in its `roles` array. The [Keycloak setup](install.md#assign-the-franki-admin-role-in-keycloak) uses the `franki` client's `admin` role. **All admitted accounts have the same access.** Changing the required role changes who can sign in. It does not create a read-only account or separate anyone’s conversation history.

The browser holds a one-use sign-in secret in tab storage during the redirect. Provider tokens stay on the host and are discarded after validation. Sign-out ends the franki session only. franki requests fresh authentication on the next sign-in. To immediately revoke existing sessions after removing a role, restart franki.

**Chat and Talk have the same tool permissions as the paired Echo.** Sign out before leaving the computer unattended. Microphone permission allows audio capture. It does not identify the speaker. Chat and Talk open separate WebSocket connections, each with a short-lived, single-use ticket from the signed-in tab. Sign-out or session expiry closes both. Typed messages follow transcript retention. [Provider sharing](providers.md) applies to chat and voice.

| Secret | Use and replacement |
| --- | --- |
| `.local/admin.key` | Signs into either browser listener only in admin key mode. See [admin recovery](operations.md) if lost or exposed. |
| Device pairing key | [Rotate it over USB](firmware.md). To revoke a lost device immediately, use **ATOM Echo setup → Generate new key → Save pairing key**. Saving disconnects the old session. |
| Setup Wi-Fi password | Generated and stored on the Echo. Read it over USB. Protect physical access and serial output. |
| Provider key, MCP tokens, OAuth client secrets and custom header values | Stored in `.local/settings.json` alongside the device key. Replace or revoke exposed credentials with the issuing service as well as updating franki. |

franki uses owner-only files for sensitive settings. Anyone controlling that account can still read or alter them. The files are not encrypted by franki.

## Skill approvals

Approving an installation saves an **Unreviewed**, inactive copy for this host. A direct request by name in Chat or voice can prompt for **Restricted** activation with zero extra permissions. Approval is tied to the installed files and current review. Only the signed-in **Skills** tab can choose **Trusted**, add lasting skill permissions or restore disabled or suspended skills. [Review skill permissions and changed files](skills.md) before granting access.

A skill needs a separate grant for each external MCP tool, even if the host already allows it. A grant cannot override **Deny**, skip **Confirm** or answer a server approval. **Every shell command requested by a skill requires confirmation**, including commands that would ordinarily run immediately. Review the command and skill name carefully. An approved command runs with your Linux account’s access.

Reviews, explanations and plans allow inspection only. Shell commands, settings changes, memory writes and external edits are blocked. External readers still need permission and a read-only declaration. Use servers you trust to honor it. To make changes, send a new explicit instruction. To cancel a pending edit and ask for advice, say or type “Cancel, just tell me what you would change.”

[One-time file approval](skills.md#review-files-once) covers the exact paths and versions shown for this request. franki rejects links, special files and changed targets. Approval ends after the read. Cancelling or disconnecting a foreground request before approval discards the proposal. Already shared data remains subject to the reply provider’s retention policy.

## Which commands need confirmation?

Direct requests to start, inspect or stop a [managed process](processes.md) or open a resource normally run immediately. The routine edit preference does not change this. Privileged and destructive operations still need approval. Skills and tool results cannot authorize a launch.

With [shell access](tools.md) enabled, routine commands such as `date`, listings, reads and new file creation can run immediately. By default, franki can run simple copies and requested moves that cannot overwrite another file. franki can also make a literal text substitution in a regular file named in your edit request. **Edits leave no recovery copy.** To review these moves and edits first, turn on **Require approval for routine moves and edits** under **Memory & MCP tools**. The setting applies to both Chat and voice.

Outside these exceptions, franki asks for approval upon detecting a replacement, permanent deletion, privileged command, uncertain write or other potentially destructive action. An approved `rm` deletes the file directly. Forgetting memory still requires approval. External tools follow their [saved permissions](tools.md#remember-a-tool-approval). Servers may also ask for approval.

**A confirmation prompt cannot guarantee that every destructive action will be caught.** A script, an unfamiliar program or a computed filename can change data without a prompt. An instruction hidden in a file, web page or tool result could mislead the model. Anything the account can access is available to a command, even if you have turned off sharing of tool results.

## Settings changes

[Settings tools](settings.md) can read configuration and change working sounds, recording duration and the chat archive timeout on a direct request. Other changes, including enabling computer access, changing the reply provider, authorizing historical indexing or shortening data retention, require approval. A settings approval expires if the configuration changes before execution. Check the full proposal in Chat or **Debug log → Confirmations** before approving.

The reply provider can receive configuration details even with all three sharing options off. These include integration names, permissions, addresses and the character prompt. The settings tools exclude API keys, pairing keys, bearer tokens and custom header values. Changing a service destination can clear credentials. Replacing or removing an integration also clears its permissions. The settings interface cannot change its own approval rules. Shell commands still have the access described above.

## Background task approval

[Background tasks](memory.md#background-tasks) belong to the host. Anyone signed in can inspect their results and approve or cancel them, including tasks requested by voice. Closing the tab or signing out leaves the task running. Choosing **Run in background** never approves an action. Each task has its own prompt, and a decision applies only to the reviewed action unless you explicitly choose a persistent grant. Restarting invalidates pending decisions.

## Chat approval and cancellation

Review the action and its arguments, including the full command and working directory for shell requests. Choose **Approve** or **Cancel** in the original chat tab within 60 seconds of franki sending the prompt. Typing “yes” or speaking into a microphone cannot approve a chat action. Closing the chat connection cancels a pending proposal. Chat cannot approve a voice request.

## What to say to confirm or cancel an action

1. Listen to the proposed action. To review it on the host, open **Debug log → Confirmations**, choose **INFO+** and make sure the log is **Live**. The highlighted `franki.confirm` line shows the pending action and countdown. For shell commands, check the full command and working directory, including any operations combined in that command.
2. Wait for the prompt to finish. Use the same browser tab or Echo that requested the action. Tap and release the button, wait for **Listening…** or the red light, say **“Yes”**, then pause or tap again to send. “Yes, please”, “Yep”, “Go ahead”, “Yes, confirm” and “Yes, confirmed” also work.
3. Say **“No”** or **“Cancel”** to decline. Words like “stop” and “wait” cancel the action even if you also said “yes”. To change the target, cancel and make a fresh request.

franki checks the whole reply locally. If you ask a question or the reply is unclear, franki repeats the proposed action and asks again. A silent tap leaves the request waiting. Saying “Start a new conversation” cancels the pending action. The original **60 seconds** start when the first prompt finishes and include transcription and validation. A repeated prompt does not restart the clock. Check **Debug log → Confirmations** for the remaining time. Without a pending request, an ordinary “yes” is part of your conversation.

If you are away from the host and the spoken preview is incomplete, cancel. Avoid approving actions based only on a model’s description of what a tool might do. Files and external tool results can contain misleading instructions.

## What happens after approval

franki keeps one foreground proposal in memory and uses it only once. Before running the action, franki checks the session, permissions and tool definition and uses the stored arguments. franki rechecks the working directory, identified file targets and memory entries for changes but cannot check every file a script might use. For [external tools](tools.md), the server receives the original arguments before it can ask for approval. The server handles any checks for concurrent changes. Only grant **Allow** to read tools you trust, since franki may repeat a tool marked read-only to verify a change.

Only task progress can move between connections. franki requires fresh target evidence on the new connection. A restart clears pending approvals. Saved tool permissions survive restarts.

By default, approval applies to one action. After an approved settings change, franki checks the saved values, replies locally and ends the request. For other actions with result sharing enabled, franki returns the successful tool result to the original conversation. This lets franki finish the request, check the result and report what happened. For a verified external edit, franki reports the readback result locally and ends that turn. A later server request for approval needs a new decision. If command results must stay local, the request ends with a local response.

franki interprets your decision locally. franki can save chat decisions, recordings, transcripts and replies. Eligible exchanges can appear later in [conversation history](memory.md) according to [provider sharing](providers.md).

For an external tool set to **Confirm**, franki asks before calling it. Select **Always allow this tool on this host** in Chat or say **“Always allow this tool”** when offered. A successful call changes the saved permission to **Allow** for that server and tool across all users and devices on this host. The permission applies even when arguments change. [Review or revoke it](tools.md#remember-a-tool-approval) in settings.

A server can ask separately using an `input_required` response with an `approval_choice` form. The server receives the arguments before presenting this second prompt. In Chat, a persistent choice on the server’s form lets that provider remember the decision. Spoken approval of the server’s form applies once. Changing franki’s permissions cannot revoke a grant saved by the provider.

A disconnect, interrupted prompt or restart can clear a pending action. Saving provider, pairing, tool or retention settings also clears it. Adjusting **Working sounds** leaves unrelated approvals intact. Recording retries and startup recovery have no tool session.

## Stop access and investigate

Disconnect or power down a misplaced Echo. Disable computer tools and revoke unneeded external grants. For immediate isolation, stop the receiver and [restart on loopback](install.md). Rotate the pairing key before returning to the LAN. Turning off a permission cannot undo a completed operation or reliably stop work already dispatched.

Under **Debug log → Security**, review up to 50 recent events, including authentication, confirmation and tool activity. The audit database omits command lines, paths, credentials, file contents and replies. Session IDs identify connections. Target identifiers change on restart. If franki cannot log the start of an action it blocks execution. The local audit database can be altered by the Linux account. The separate recording log may contain sensitive text. Host process monitoring and operating system logs can include the full shell command.
