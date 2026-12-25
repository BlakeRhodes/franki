# Topics, memory and forgetting

Franki keeps short-term topic context and a searchable local archive. **A topic expiring does not delete its recordings or archive.**

## Try a memory

1. With a reply provider and memory sharing enabled, ask “Remember that I prefer green tea.”
2. Ask “What tea do I prefer?” Check the response and the `franki.tools` lines in **Debug log**.
3. Return after 30 minutes without discussing that topic and ask again. Franki can search for the preference even after conversational context expires.

Each topic has its own 30-minute inactivity timer that survives restarts. The model can choose from the 24 most recently active eligible topics using their titles and the current topic ID. If routing fails, Franki starts fresh and logs a warning.

Franki automatically includes up to 24 complete question-and-answer pairs from the selected topic, starting with the most recent and fitting them into about 3,000 tokens. Longer exchanges leave room for fewer pairs. Older turns remain searchable. Try “What did we discuss yesterday about the garden?” and then “What did I ask right after that?”

## Browse the archive on this computer

1. Sign in to the local host interface and open **Memory**. You can browse even if you have no reply provider configured.
2. Search for words in a topic or its text. Leave the search empty to see the most recently updated entries. Choose **Conversations** or **Saved notes** to narrow the results. You can also pick the day the entry was created, using the host’s calendar. Select **Search**.
3. Expand a result to read it. For a conversation, Franki shows up to two exchanges on either side from the same topic. An ellipsis marks a shortened neighboring exchange.
4. Choose **Open exchange** to read it in full and keep following the topic. Choose **Back to match** to return. Use **Previous** and **Next** to browse more search results.

The tab is read-only. It searches the full local archive, including entries hidden from the reply provider. These searches do not contact a model. Switching tabs clears the search and results.

## What is stored

Franki archives transcripts and final answers in `.local/memory.sqlite3` and imports eligible older recordings on startup. Each exchange has one entry per recording. A successful retry updates the saved reply and keeps its original creation date. Provider reasoning and intermediate tool continuations are excluded.

Transcripts recorded without a configured reply provider are searchable as soon as processing finishes. These and older recordings imported without a known topic have no neighboring turns.

| Tool | Purpose |
| --- | --- |
| `memory__remember_memory` | Save a fact, preference or decision. Identical notes are deduplicated. |
| `memory__search_memory` | Search by keyword or list recent entries. Filter by `kind` (note or conversation) and `day` (today, yesterday or YYYY-MM-DD). Use `next_offset` to page through matches. |
| `memory__read_memory` | Read one matching ID. Set `context` to 1, 2 or 3 for nearby exchanges on each side within that topic. |
| `memory__forget_memory` | Remove one entry after spoken confirmation. |

Search matches any of the first 32 keywords and gives extra weight to the exact phrase. A short, distinctive phrase often works best. The built-in MCP server runs in process without a separate listener. When you ask by voice, retrieved excerpts and requested entries can go to your chosen provider. [Provider privacy](providers.md) controls future retrieval and sharing. Turning off sharing leaves the archive in place.

## Forget something

Ask “Find the saved note about my tea preference and forget it.” Clarify which entry you mean. Listen to the proposed deletion and [confirm](security.md) one entry at a time. A note and the exchange that mentioned it may be separate entries. Deleting an exchange removes its whole entry, including other details within it. The rest of the topic stays in the archive.

To remove source files too, explicitly ask Franki to **forget the conversation and permanently delete its original recording and transcript**. Check that the prompt mentions both operations. This option is available through the paired Echo for archived conversations. Franki rechecks the source files before deletion.

Ordinary forgetting leaves the original recording and transcript. Forgotten conversations are marked to prevent startup import or a retry from restoring them. Neither operation removes generated replies, synthesized audio, audit records, backups or copies already sent to providers. A later conversation can mention the same information again. See [storage and recovery](operations.md).

## Use a separate local MCP client

For trusted integrations only, the standalone memory server can use standard input and output.

```sh
uv run --no-sync python -m franki.memory_mcp --database .local/memory.sqlite3
```

An independent client with access to this database operates outside the Echo’s confirmation and provider-sharing controls. Stop it before backing up or restoring the database.
