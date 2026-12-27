# Conversations, knowledge and forgetting

The browser and Echo share one local archive. With [memory sharing](providers.md) enabled, Franki chooses a conversation for each request. Try “Help me plan a trip to Venice,” followed by “How about in May?” Switch subjects, then say “Let’s go back to the Venice trip.” To force a fresh start, say “Start a new conversation.”

## Conversation & memory

Open **Franki configuration → Conversation & memory**. Enter a whole number, select minutes, hours or days, then save the duration. The default is six hours.

- **Active** is the current conversation. Its title and expiration appear in **Memory**.
- **Dormant** conversations can resume before their individual timers expire. Activity in a different conversation leaves their timers alone.
- **Archived** conversations can supply relevant historical excerpts to a fresh conversation. Expiration is permanent. Lengthening the timeout later does not reopen them.

The reply model sees short previews of the active conversation and up to five alternatives when routing. It can ask for clarification. The answer receives only the selected conversation’s working history, including available summaries, pending tasks and recent complete exchanges. A fresh conversation has no earlier dialogue. Relevant knowledge and archived excerpts can still inform the answer. Provider capacity, tool schemas, the request and space for a reply determine how much fits.

## What Franki learns

Say “I prefer green tea in the morning.” After Franki finishes speaking, give the background worker time to process it. Try “What tea do I prefer?” and “How do you know?” To correct it, say “Actually, I prefer black tea in the morning now, instead of green tea.”

The reply provider can receive completed exchanges and related knowledge for summarization and extraction. These extra requests can incur charges. Franki looks for facts, preferences, relationships, decisions, project information and commitments. Each automatic entry links to supporting exchanges. Repetition can add evidence, a clear correction can replace an older entry, and conflicting information can be marked uncertain. Review sources before relying on a memory. Models can miss details or misinterpret a statement. Avoid speaking secrets.

Turning off memory sharing disables automatic history, routing, learning and indexing. Franki still keeps a local archive. A private exchange remains unavailable to automatic recall. Pending eligible work can resume after restart. Completed tool names and observed file changes can accompany eligible history. Raw transcripts and spoken answers may contain private data.

## Semantic search

This feature starts disabled. Ordinary keyword searches need no external service.

1. Open **Franki configuration → Semantic search**. Choose **Ollama** or **OpenAI-compatible**. Enter the base URL, such as `http://127.0.0.1:11434` for Ollama or an endpoint ending in `/v1` for OpenAI-compatible services. Remote credentials require HTTPS.
2. Enter an embedding model or use **Load models**. A listed chat model may lack embedding support. Supply a separate API key if required. A blank key retains the saved credential only for the same provider and server.
3. Choose **Test connection** to send a fixed test phrase and detect dimensions. Enable semantic search and **Save settings** to authorize queries and eligible new data. This leaves the reply model and its credentials unchanged.
4. Review **Index status**. Changes to the model or endpoint select a separate index. **Rebuild index** recreates eligible vectors for the saved configuration. Work runs in batches and resumes after a restart.

The embedding server receives search queries and eligible exchanges, knowledge and summaries. Vectors stay in SQLite on this host. Loopback servers index eligible history automatically. For other servers, **Include eligible existing history** starts unchecked. Enabling it authorizes sending existing eligible content to the displayed destination, including during rebuilds. The date and destination are saved. Changing servers requires fresh consent. Revocation cannot retract data already sent. A local proxy can still forward data elsewhere, so use a server you trust.

## Browse memory

Sign in to the host and open **Memory**. The local browser can read entries hidden from the reply provider.

- **Conversations** shows titles, lifecycle states, summaries, tasks and ordered exchanges.
- **Knowledge** shows learned information. Expand a record and follow a source link to inspect the original exchange.
- **Search** offers local keyword, semantic or hybrid search. The last two send the query to the configured embedding provider when available. Hybrid combines keyword and vector rankings. Franki falls back to keywords when the provider is unavailable. Leave the query blank to browse by recency. Filter by type or the creation date on the host.

Expand an exchange to inspect up to two neighboring turns on each side. Choose **Open exchange** to see a full entry. Use **Previous** and **Next** to page through results. **Debug log → Context** shows routing, history size, retrieval time, fallback and matches. Select **DEBUG+** to inspect ranked candidate IDs and matches.

## Forget something

Ask “Find the saved note about my tea preference and forget it.” Listen to the proposed scope and [confirm](security.md) only the intended deletion. Forgetting a learned note also forgets its supporting exchanges in the archive. An exchange may contain other details. Forgetting an exchange invalidates dependent knowledge, summaries, queued work and vectors. Rebuilding the index cannot restore a forgotten record.

Normal forgetting leaves the original files. To remove source files too, ask Franki to **forget the exchange and permanently delete its original recording and transcript**. Check that the confirmation mentions both operations. Franki rechecks the files before deletion. Neither operation removes audit records, generated reply files, backups, copies already sent to a provider or independent mentions in other conversations. See [storage and recovery](operations.md).

## Use a separate local MCP client

For trusted integrations only, the local memory server provides `remember_memory`, `search_memory`, `read_memory` and `forget_memory` over standard input and output. Search by keyword or filter by day and kind. Use the returned IDs to read nearby turns and supporting sources.

```sh
uv run --no-sync python -m franki.memory_mcp --database .local/memory.sqlite3
```

An independent client with database access operates outside the voice confirmation flow. Stop it before backing up or restoring the database.
