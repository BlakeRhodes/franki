# Conversations, knowledge and forgetting

Chat, browser voice and the Echo share one local archive. With [memory sharing](providers.md) enabled, each Chat tab keeps its own conversation. Changing subjects or typing “start a new conversation” keeps you in that thread.

- Choose **New chat** to clear the view and start fresh on your next message.
- Choose **Saved chats** to open an eligible chat or voice conversation. Review the messages, then type your follow-up. A voice request or another tab can change which conversation is active on the host without changing your selection.
- Signing in or reloading opens an empty view. If a conversation expires or sharing settings prevent access, choose a different chat or start a new one. You can still browse archived conversations in **Memory**.

For Talk and the Echo, Franki chooses a conversation from what you say. Try “Help me plan a trip to Venice,” followed by “How about in May?” Switch subjects, then say “Let’s go back to the Venice trip.” Say “Start a new conversation” for a fresh start.

## Conversation & memory

Open **Franki configuration → Conversation & memory**. Enter a whole number, select minutes, hours or days, then save the duration. The default is six hours.

- **Active** is the current conversation. Its title and expiration appear in **Memory**.
- **Dormant** conversations can resume before their individual timers expire. Activity in a different conversation leaves their timers alone.
- **Archived** conversations can supply relevant historical excerpts to a fresh conversation. Expiration is permanent. Lengthening the timeout later does not reopen them.

For voice routing, the reply model sees short previews of the active conversation and up to five alternatives. It can ask for clarification. The answer receives only the selected conversation’s working history, including available summaries, pending tasks and recent complete exchanges. A fresh conversation has no earlier dialogue. Relevant knowledge and archived excerpts can still inform the answer. Provider capacity, tool schemas, the request and space for a reply determine how much fits.

## Resuming unfinished work

With memory and file sharing enabled, an unfinished edit follows its conversation across Chat, Talk and Echo. You can switch subjects and return to an eligible conversation. Short replies such as “check again” can continue its active task directly. A new conversation starts without the previous task. Complete an approval on the connection where it appeared.

If Franki needs more information before changing something, answer her question in the same conversation. For example, if she asks where a new field belongs, you can say “A column in the Devices table. Leave the cells blank.” A simple “try again” repeats an outstanding question. For other blocked tasks you can say “Okay, try again.” Franki keeps the original assignment and includes the previous failure and your clarification on the retry. The specialist still needs fresh evidence and any required approval. If a change may have already run, use “check again” to verify it first.

Franki keeps task progress in memory. Expiration, forgetting a supporting exchange, changes to sharing or connection settings, and restarting the host can discard it. After a restart, select the conversation in **Saved chats** or ask to resume by subject over voice. Franki can use a recent request in the selected conversation to identify the integration and inspect the current resource. Give the exact name or ID again if needed. Previous replies cannot establish whether a change succeeded.

## Why does Franki ask for a topic on voice?

If several conversations seem relevant or the selected one conflicts with the words in your question, Franki may ask “Which conversation did you mean?” This stops the request before Franki answers or uses tools. A common word shared with an older conversation can trigger the question unnecessarily.

Name the subject and repeat the voice request, or select the conversation in **Saved chats** and type your question.

## What Franki learns

Say “I prefer green tea in the morning.” After Franki finishes speaking, give the background worker time to process it. Try “What tea do I prefer?” and “How do you know?” To correct it, say “Actually, I prefer black tea in the morning now, instead of green tea.”

The reply provider can receive completed exchanges and related knowledge for summarization and extraction. These extra requests can incur charges. Franki looks for facts, preferences, relationships, decisions, project information and commitments. Each automatic entry links to supporting exchanges. Repetition can add evidence, a clear correction can replace an older entry, and conflicting information can be marked uncertain. Review sources before relying on a memory. Models can miss details or misinterpret a statement. Avoid sharing secrets.

Turning off memory sharing disables automatic history, routing, learning and indexing. Franki still keeps a local archive. A private exchange remains unavailable to automatic recall. Pending eligible work can resume after restart. Completed tool names and observed file changes can accompany eligible history. Messages, transcripts and replies may contain private data.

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

Ask “Find the saved note about my tea preference and forget it.” Review the proposed scope and [confirm](security.md) only the intended deletion. Forgetting a learned note also forgets its supporting exchanges in the archive. An exchange may contain other details. Forgetting an exchange invalidates dependent knowledge, summaries, queued work and vectors. Rebuilding the index cannot restore a forgotten record.

Normal forgetting leaves the original files. To remove source files too, ask Franki to forget the exchange and permanently delete the original chat message or the original recording and transcript. Check that the confirmation mentions both operations. Franki rechecks the files before deletion. Neither operation removes audit records, generated reply files, backups, copies already sent to a provider or independent mentions in other conversations. See [storage and recovery](operations.md).

## Use a separate local MCP client

For trusted integrations only, the local memory server provides `remember_memory`, `search_memory`, `read_memory` and `forget_memory` over standard input and output. Search by keyword or filter by day and kind. Use the returned IDs to read nearby turns and supporting sources.

```sh
uv run --no-sync python -m franki.memory_mcp --database .local/memory.sqlite3
```

An independent client with database access operates outside Franki’s chat and voice confirmation flow. Stop it before backing up or restoring the database.
