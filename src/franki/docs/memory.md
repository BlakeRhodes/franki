# Topics, memory and forgetting

Franki keeps short-term topic context and a searchable local archive. **A topic expiring does not delete its recordings or archive.**

## Try a memory

1. With a reply provider and memory sharing enabled, ask “Remember that I prefer green tea.”
2. Ask “What tea do I prefer?” Check the response and the `franki.tools` lines in **Debug log**.
3. Return after 30 minutes without discussing that topic and ask again. Franki can search for the preference even after conversational context expires.

Each topic has its own 30-minute inactivity timer that survives restarts. The model uses the active topic and eligible topic titles to route a question. Only messages from the selected unexpired topic enter its automatic context. Ambiguous speech can be misrouted. If routing fails, Franki starts fresh and logs a warning.

## What is stored

Franki archives transcripts and final answers in `.local/memory.sqlite3` and imports eligible older recordings on startup. Provider reasoning and intermediate tool continuations are excluded. The built-in MCP server runs in process without a separate listener.

| Tool | Purpose |
| --- | --- |
| `memory__remember_memory` | Save a fact, preference or decision. Identical notes are deduplicated. |
| `memory__search_memory` | Find matching notes or conversations by keyword, or list recent entries. |
| `memory__read_memory` | Read a matching entry by ID. |
| `memory__forget_memory` | Remove one entry after spoken confirmation. |

Retrieved excerpts can be sent to your chosen provider. [Provider privacy](providers.md) controls future retrieval and sharing. Turning it off does not clean up the database.

## Forget something

Ask “Find the saved note about my tea preference and forget it.” Clarify which entry you mean. Listen to the proposed deletion and [confirm](security.md) one entry at a time. A note and the conversation that mentioned it may be separate entries. Deleting a conversation removes that whole entry, including other details within it.

To remove source files too, explicitly ask Franki to **forget the conversation and permanently delete its original recording and transcript**. Check that the prompt mentions both operations. This option is available through the paired Echo for archived conversations. Franki rechecks the source files before deletion.

Ordinary forgetting leaves the original recording and transcript. Forgotten conversations are marked to prevent startup import or a retry from restoring them. Neither operation removes generated replies, synthesized audio, audit records, backups or copies already sent to providers. A later conversation can mention the same information again. See [storage and recovery](operations.md).

## Use a separate local MCP client

For trusted integrations only, the standalone memory server can use standard input and output.

```sh
uv run --no-sync python -m franki.memory_mcp --database .local/memory.sqlite3
```

An independent client with access to this database operates outside the Echo’s confirmation and provider-sharing controls. Stop it before backing up or restoring the database.
