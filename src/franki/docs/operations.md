# Storage, updates and recovery

Franki stores private state in `.local/` under its working directory by default. Keep that directory private, including any copies. Start Franki from the same project root each time. Starting elsewhere can create a different set of keys and an empty archive.

## What lives where

| Path under the data directory | Contents |
| --- | --- |
| `admin.key` | Local admin credential |
| `tls/ca.key` and `tls/ca.pem` | Private CA signing key and public certificate used for the Echo connection |
| `settings.json` | Pairing and service credentials, model, prompt, permissions, working sounds and retention |
| `network.json` | Optional reserved address pair for LAN audio |
| `recordings/` | Browser (`browser-*.wav`) and Echo (`atom-*.wav`) recordings, transcript text and JSON, response text and JSON, speech status and timings |
| `recordings/*.events.jsonl` | Timestamped events for voice requests and background reports. These follow response retention and count toward recording storage. |
| `recordings/*.research.json` and `*.research.timing.json` | Report tracking IDs, status, file references and diagnostics. These follow response retention. |
| `files/` | [Markdown answers](tools.md) shown in **Files**. Recording retention, recording storage limits and forgetting conversations leave these documents in place. |
| `research/papers/` | Downloaded PDFs used by active requests or cited by published documents |
| `research/research.sqlite3` | Publication metadata, page text, search index and citations |
| `speech/` | Synthesized reply WAVs |
| `memory.sqlite3` | Topics, notes, archived conversations, completed tool summaries with eligible file paths and forgotten-recording markers |
| `security.sqlite3` | Security events |
| `models/`, `voices/` | Downloaded Whisper and Piper files |
| `platformio8/` | Firmware toolchain under the checkout’s `.local/` when using the documented build commands |

For a custom directory, pass `--data-dir` with the same private path on every start. The receiver looks for keys, network configuration, recordings and models there. Use the same `--data-dir` for `python -m franki.echo_tls` and `scripts/pair-echo.py`. The standalone asset command uses `.local/` in the current directory. With a custom location, the receiver can download models there on first use.

## Research storage

Papers remain available while a request is active. On completion or cancellation, Franki removes uncited downloads and index entries unless another request or published report uses them. Standalone source notes also retain cited papers. Removing a report on the host releases its references on the next startup. Keep reports, research data and memory together when backing up and restoring.

Individual papers are limited to 25 MiB and 500 pages. The PDF collection has a separate 2 GiB limit. Existing papers stay in place when the limit is reached. The search database also needs free disk space.

## Set retention before accumulating recordings

Go to **Franki configuration → Storage and retention**. Choose separate lifetimes for audio, transcripts, replies and timings, and security events. Select **Save retention settings**.

- **0 days** keeps a category indefinitely. This is the default.
- **1–3650 days** permanently removes expired data, including existing files. Cleanup runs at startup and hourly when idle. File age follows modification time. A content-free status can remain beside a WAV to prevent automatic reprocessing.
- **Recording storage limit** defaults to 2048 MiB across recordings and speech. It accepts 64–65536 MiB. Franki reserves room for pending work and checks for at least 128 MiB of additional free space. It can reject a recording or retry near the limit. Lowering the limit does not immediately free space.

These settings leave [long-term memory](memory.md), backups and model caches alone. Stored replies can contain provider output and private tool results. Saving retention settings interrupts the active request and clears any pending confirmation.

## Stop and back up

Let active requests and any running commands finish. Wait for playback to end. Stop foreground Franki with **Ctrl+C**. Stop any standalone memory client. If you run an existing service, use its service manager instead. Keep the host stopped while copying the databases and any associated journal files.

With a custom `--data-dir`, replace both occurrences of `.local` in the backup commands with that directory’s path. The default example copies all state and caches into a new private folder under home. Check available space first. Keep backups outside the checkout and out of shared or synced folders.

```sh
du -sh .local
backup=$(mktemp -d "$HOME/.franki-backup.XXXXXXXX") &&
  cp -a .local "$backup/" &&
  printf 'Backup directory: %s\n' "$backup"
```

Check that the copy succeeded before changing anything. Keep a protected off-device copy if needed. Backups retain keys, recordings and memories that you may later forget.

## Update a checkout

With the host stopped and backed up, run `git status --short --branch` from the project root. For a clean `main` tracking `origin/main`, use `git pull --ff-only`. If you have local edits, a different branch or divergent commits, reconcile them before continuing.

After updating the source, run these commands for a default installation. Include `--group firmware` on the sync command if you also use PlatformIO.

```sh
uv sync --locked
uv run --no-sync python -m franki.assets
uv run --no-sync franki
```

If you run Franki as a service, replace the last command with a service restart. For custom paths, addresses or ports, include your original start options. Reopen the host page, sign in and [make a new recording](index.md) from each input you use. Firmware changes require a [separate USB upload](firmware.md).

## Keep the Echo trust intact

Each receiver start issues a new server certificate valid for up to 365 days under the same CA. Check its expiry in **ATOM Echo setup**. Restart Franki before expiry. Restarting the receiver or changing its IP does not require reflashing while the CA remains the same.

Keep the `tls/` directory (0700) and both files (0600) in a protected backup. The CA lasts 3650 days. Run `uv run --no-sync python -m franki.echo_tls` to see its fingerprint and expiry. If one file is missing or the pair mismatches, restore the matching pair with the receiver stopped. Losing both creates a new identity on the next start.

For a lost, compromised or expiring CA, stop Franki, move the old `tls/` directory to private storage, generate a new CA and [rebuild and reflash](firmware.md). Rotate the device key, especially if the previous CA could be in someone else’s hands. Replacing the CA without updating the board prevents it from connecting.

## Recover access or settings

- **Lost admin key.** If the file exists and is private, read it on the host. If compromised, stop Franki, move `admin.key` into a private location outside the checkout and restart. Franki generates a new key. The Echo pairing key is separate.
- **Lost or exposed device key.** Use [pairing key rotation](security.md). Update the device after saving the replacement.
- **Startup fails after an address change.** Use the [loopback-only command](install.md) and correct the address reservations, firewall and `network.json` before restarting normally.
- **Damaged settings.** Stop Franki and preserve the current data directory. Restore just `settings.json` from a known good backup with owner-only permissions. Start on loopback, review keys, provider sharing, computer access and MCP permissions, then reconnect. An older backup can restore revoked credentials.
- **Damaged memory database.** Stop all clients and preserve the entire current database and its journals separately. Restore a consistent stopped backup as a unit. Mixing files from different snapshots risks data loss. Restoring an old archive loses newer changes and can reintroduce forgotten information.

## What resumes after a restart

The host runs managed reports in its own process. Disconnecting or signing out leaves research running. Restarting the host interrupts unfinished reports and clears temporary workspaces. Franki restores recent statuses without resending requests to a provider. Ask again to start an interrupted report.

Check the [debug log](troubleshooting.md) after recovery. Franki can finish pending transcriptions and generate replies for them. She also checks the newest recording for an unanswered transcript. A configured provider can receive these transcripts. Startup recovery has no tool access. Recovered browser replies appear in the log without playback. If reply generation was interrupted, Franki marks the latest attempt as an error and waits for an explicit retry.

Earlier versions may have left a `tasks.sqlite3` database and associated private drafts. Franki preserves those files but no longer resumes that work. No approval survives a restart. If a command may already have run, check its effects before giving a new request.
