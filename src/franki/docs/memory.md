# Topics, memory and forgetting

When [memory sharing](providers.md) is on, Franki uses recent conversation, the selected topic and relevant entries from a local archive. **A topic expiring does not delete its recordings or archive.**

## Try a memory

1. With a reply provider and memory sharing enabled, ask “Remember that I prefer green tea.”
2. Ask “What tea do I prefer?” Check the response and the `franki.tools` lines in **Debug log**.
3. Return after 30 minutes without discussing that topic and ask again. Franki can search for the preference even after conversational context expires.

## How Franki follows a conversation

Try “Create a file called alphabet.md with letters A through Z in a table.” Then say “Now replace the letters with hot dog emojis.” Franki can use the path recorded when the shell created the document even if the second request gets a new topic. She should read the file again and ask for [approval](security.md) before replacing it.

- **Recent exchanges** include eligible, complete questions and answers from the last 30 minutes across active topics, in order. The most recent exchanges take priority. A new topic or a failed routing request still keeps this history.
- **Topics** add earlier turns from the selected conversation. The router gets up to 24 active topic titles, the active ID and a short preview of the last two exchanges in that topic. Each topic expires after 30 minutes of inactivity. The timers survive restarts.
- **Related memories** come from a local keyword search. Franki can include up to four matching excerpts from saved notes or earlier conversations, skipping exchanges already in history. She can also search and read specific memories using tools. Try “What did we discuss yesterday about the garden?”

The history budget is about **300,000 tokens**. Franki adds each exchange once and drops whole pairs starting with the oldest when space runs out. Smaller models may have less room. Longer inputs can increase latency and provider charges.

For smaller context windows Franki can keep a short summary of earlier observed file changes when the full exchanges no longer fit. During a long task she keeps tool calls with their results and can replace older rounds with a progress summary. These summaries use spare context space. The original exchanges stay in the archive.

Open **Debug log → Context** to see the topic, recent and older exchange counts, completed tool count, memory matches and estimated history tokens. **DEBUG+** shows the latest included recording IDs and matching memory IDs. You can match these against the recording log and the Memory tab. Automatic history and retrieval are disabled when memory sharing is off.

## See what Franki remembers

You can ask “What do you remember about my garden?” with memory sharing on. To see the full archive locally, use the Memory tab.

1. Sign in to the local host interface and open **Memory**. You can browse even if you have no reply provider configured.
2. Search for words in a topic or its text. Leave the search empty to see the most recently updated entries. Choose **Conversations** or **Saved notes** to narrow the results. You can also pick the day the entry was created, using the host’s calendar. Select **Search**.
3. Expand a result to read it. For a conversation, Franki shows up to two exchanges on either side from the same topic. An ellipsis marks a shortened neighboring exchange.
4. Choose **Open exchange** to read it in full and keep following the topic. Choose **Back to match** to return. Use **Previous** and **Next** to browse more search results.

The tab is read-only. It searches the full local archive, including entries hidden from the reply provider. These searches do not contact a model. Switching tabs clears the search and results.

## What is stored

Franki archives transcripts and final answers in `.local/memory.sqlite3` and imports eligible older recordings on startup. Each exchange has one entry per recording. A successful retry updates the saved reply and keeps its original creation date.

With file and memory sharing on, each exchange can include completed tool names. When command sharing is also on, successful shell commands can record the working directory and up to eight verified paths in each group of created, modified or removed files. These details travel with eligible conversation history and are removed when you forget the exchange. Franki excludes raw tool arguments and results, shell commands, file contents and provider reasoning from these summaries. The transcript or spoken answer itself may still include private information.

Transcripts recorded without a configured reply provider are searchable as soon as processing finishes. These and older recordings imported without a known topic have no neighboring turns. An approval reply can be a separate exchange from the original request. Task controls can also appear in the archive.

Unfinished [background tasks](tools.md) reference the original exchange in a separate local checkpoint. The checkpoint omits the provider conversation, raw commands, command output and spoken approvals. After a restart, ask Franki to resume a task by number. Forgetting the original exchange prevents recovery. Completion or cancellation removes the task checkpoint.

## Memory tools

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
