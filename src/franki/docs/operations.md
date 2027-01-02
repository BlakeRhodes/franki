# Storage, updates and recovery

franki stores private state in `.local/` under its working directory by default. Keep that directory private, including any copies. Start franki from the same project root each time. Starting elsewhere can create a different set of keys and an empty archive.

## What lives where

| Path under the data directory | Contents |
| --- | --- |
| `auth.json` | Optional [browser authentication method and issuer](install.md#sign-in-with-keycloak). Preserve this file when restoring an OIDC installation. |
| `admin.key` | Local admin credential, ignored in OIDC mode |
| `tls/ca.key` and `tls/ca.pem` | Private CA signing key and public certificate used for the Echo connection |
| `settings.json` | Pairing and service credentials, reply and embedding models, character prompt, sharing, integrations, feature flags, recording limit, grumbles, archive timeout, retention and skill reviews (permissions, sources and file hashes) |
| `skill-suspended-*` | Records that keep changed skills inactive until reviewed again |
| `network.json` | Optional reserved address pair for LAN audio |
| `wireguard.json` | Optional [phone listener](install.md) interface, host address and allowed peer |
| `wireguard/phone-ca.crt` and `wireguard/server.pem` | Public phone CA and private HTTPS server credentials, separate from Echo TLS |
| `recordings/` | Browser (`browser-*.wav`) and Echo (`atom-*.wav`) recordings, transcript text and JSON, response text and JSON, speech status and timings |
| `recordings/chat-*` | Typed messages (transcript retention), replies and timings (response retention). Chat creates no audio files. |
| `recordings/*.events.jsonl` | Timestamped events for chat and voice requests. These follow response retention and count toward recording storage. |
| `speech/` | Synthesized reply WAVs |
| `images/uploads/`, `images/generated/`, `images/thumbnails/` | Private image files. Keep these with the matching metadata and exchange links in `memory.sqlite3`. |
| `engines/stable-diffusion-cpp/`, `models/images/` | Optional local image runtime, cached archive and weights |
| `memory.sqlite3` | Current voice conversation and last voice input time, conversations, exchanges, summaries, knowledge with supporting sources, maintenance jobs, local indexes and forgotten-recording markers |
| `security.sqlite3` | Security events |
| `models/`, `voices/` | Downloaded Whisper and Piper files |
| `platformio8/` | Firmware toolchain under the checkout’s `.local/` when using the documented build commands |

For a custom directory, pass `--data-dir` with the same private path on every start. The receiver looks for keys, network configuration, recordings and models there. Use the same `--data-dir` for `python -m franki.echo_tls` and `scripts/pair-echo.py`. The standalone asset command uses `.local/` in the current directory. With a custom location, the receiver can download models there on first use.

## Choose between archiving, retention and forgetting

- To keep a thread in **Saved chats** longer, change **Conversation & memory** before it expires. Archiving keeps the exchanges searchable in [Memory](memory.md).
- To remove old audio, chat input files, replies, timings or security events on a schedule, use **Storage and retention**. These limits leave the memory database intact.
- To remove an exchange from the archive, [ask franki to forget it](memory.md). Specify whether to delete the original input files too. Review the proposed scope before approving.

## Set retention before accumulating recordings

Go to **franki configuration → Storage and retention**. Set how long to keep audio, **Transcripts and chat messages**, **Replies and timings**, and security events. Select **Save retention settings**.

- **0 days** keeps a category indefinitely. This is the default.
- **1–3650 days** permanently removes expired data, including existing files. Cleanup runs at startup and hourly when idle. File age follows modification time. A content-free status can remain beside a WAV to prevent automatic reprocessing.
- **Recording and image storage limit** defaults to 2048 MiB across recordings, speech, images and thumbnails. It accepts 64–65536 MiB. franki reserves room for pending work and checks for at least 128 MiB of additional free space. It can reject a message, recording or retry near the limit. Lowering the limit does not immediately free space.

Images survive recording cleanup and forgotten exchanges. Confirm **Delete permanently** in **Images** to remove a picture, its thumbnail and all its links. Conversation text, downloaded copies and backups remain.

These settings leave [long-term memory](memory.md), backups and model caches alone. Stored replies can contain provider output and private tool results. Saving retention settings interrupts the active request and clears any pending confirmation.

## Stop and back up

Let active requests and any running commands finish. Wait for playback to end. Stop foreground franki with **Ctrl+C**. Stop any standalone memory client. If you run an existing service, use its service manager instead. Keep the host stopped while copying the databases and any associated journal files.

With a custom `--data-dir`, replace both occurrences of `.local` in the backup commands with that directory’s path. The example copies the data directory into a new private folder under home. Check available space first. Keep backups outside the checkout and out of shared or synced folders.

```sh
du -sh .local
backup=$(mktemp -d "$HOME/.franki-backup.XXXXXXXX") &&
  cp -a .local "$backup/" &&
  printf 'Backup directory: %s\n' "$backup"
```

[Skill files](skills.md) live outside the data directory, even with a custom `--data-dir`. If you use skills, back up `~/.franki/skills/` and any shared `~/.agents/skills/` folders separately under the host account. Keep the matching settings and suspension records together. After restoring, choose **Skills → Refresh** and review trust levels and permissions. Old settings can restore revoked grants.

Check that the copy succeeded before changing anything. Keep a protected off-device copy if needed. Backups retain keys, recordings and memories that you may later forget.

## Update a checkout

If you previously named an external server `settings`, rename it before upgrading and have its credentials available. The built-in settings server now reserves that name. franki skips a conflicting external server until you rename it. After renaming, re-enter credentials, review tool permissions and check any web search mapping.

When upgrading from subject-based voice selection, keep your current database in place. On startup, franki adds a voice session table to the archive and preserves existing conversations. The first voice message starts a new conversation. Later restarts keep the voice session if it is still eligible.

Only for older betas that predate the conversations and knowledge schema, stop the host and set aside the old memory database, its journals, recordings and speech directory together. Keep the settings, security database, credentials and installed models. franki cannot import those legacy archives or bulk-import transcripts.

With the host stopped and backed up, run `git status --short --branch` from the project root. For a clean `main` tracking `origin/main`, use `git pull --ff-only`. If you have local edits, a different branch or divergent commits, reconcile them before continuing.

After updating the source, run these commands for a default installation. Include `--group firmware` on the sync command if you also use PlatformIO.

```sh
uv sync --locked
uv run --no-sync python -m franki.assets
uv run --no-sync franki
```

If you run franki as a service, replace the last command with a service restart. Skip the asset command for a chat-only installation. For custom paths, addresses or ports, include your original start options. Reopen the host page, sign in and [send a message or make a recording](index.md) from each input you use. Firmware changes require a [separate USB upload](firmware.md).

## Keep the Echo trust intact

Each receiver start issues a new server certificate valid for up to 365 days under the same CA. Check its expiry in **ATOM Echo setup**. Restart franki before expiry. Restarting the receiver or changing its IP does not require reflashing while the CA remains the same.

Keep the `tls/` directory (0700) and both files (0600) in a protected backup. The CA lasts 3650 days. Run `uv run --no-sync python -m franki.echo_tls` to see its fingerprint and expiry. If one file is missing or the pair mismatches, restore the matching pair with the receiver stopped. Losing both creates a new identity on the next start.

For a lost, compromised or expiring CA, stop franki, move the old `tls/` directory to private storage, generate a new CA and [rebuild and reflash](firmware.md). Rotate the device key, especially if the previous CA could be in someone else’s hands. Replacing the CA without updating the board prevents it from connecting.

## Recover access or settings

- **Keycloak unavailable.** Check issuer reachability, the exact callback and the client role. To deliberately return to local key sign-in, stop franki, preserve `auth.json` privately, set it to `{"method":"admin_key"}` and restart on loopback. Review the existing key first. Restore the OIDC file and restart before resuming phone access.
- **Lost admin key.** If the file exists and is private, read it on the host. If compromised, stop franki, move `admin.key` into a private location outside the checkout and restart. franki generates a new key. The Echo pairing key is separate.
- **Lost or exposed device key.** Use [pairing key rotation](security.md). Update the device after saving the replacement.
- **Startup fails after an address change.** Use the [loopback-only command](install.md) and correct the address reservations, firewall and `network.json` before restarting normally.
- **Replies stopped after a settings change.** Use **franki configuration → Model & character** to select a working provider and model together. Check credentials, save and try a new request. You can use the browser controls without a working reply model.
- **Damaged settings.** Stop franki and preserve the current data directory. Restore just `settings.json` from a known good backup with owner-only permissions. Start on loopback, review keys, provider sharing, computer access and MCP permissions, then reconnect. An older backup can restore revoked credentials.
- **Damaged memory database.** Stop all clients and preserve the entire current database and its journals separately. Restore a consistent stopped backup as a unit. Mixing files from different snapshots risks data loss. Restoring an old archive loses newer changes and can reintroduce forgotten information.

## What resumes after a restart

Check the [debug log](troubleshooting.md) after recovery. franki does not automatically retry interrupted chats. Check for completed actions before sending a message again.

For voice, franki can finish pending transcriptions and generate replies for them. On startup, franki also checks the newest recording for an unanswered transcript. A configured provider can receive these transcripts. Startup recovery has no tool access. Recovered browser replies appear in the log without playback. If reply generation was interrupted, franki marks the latest attempt as an error and waits for an explicit retry.

No approval survives a restart. If a command may already have run, check its effects before giving a new request.
