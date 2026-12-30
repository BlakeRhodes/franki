# Conversations, knowledge and forgetting

Chat, browser voice and the Echo share one local archive. With [memory sharing](providers.md) enabled, each Chat tab keeps its own conversation. Changing subjects or typing “start a new conversation” keeps you in that thread.

## Saved chats sidebar

With memory sharing on, the left panel shows conversations you can resume, newest activity first. Each row shows the conversation title and last activity in your browser’s time zone. The highlight marks the conversation selected in this tab.

- Choose **New chat** to clear the view and start fresh on your next message.
- Select a conversation in the **Saved chats** sidebar on the left. Use the panel icon labeled **Hide saved chats** or **Show saved chats**.
- On narrow screens the list starts hidden and opens over the thread. Choose a chat or tap outside the panel to close it. Escape also works while the panel has focus.
- Finish or stop a reply, or resolve a pending approval, before switching conversations. Switching preserves text you have typed but haven’t sent. Check the selected title before sending.
- Signing in or reloading opens an empty thread. If a conversation expires or sharing settings prevent access, choose a different chat or start a new one. You can still browse archived conversations in **Memory**.

The sidebar includes eligible voice conversations. Opening one lets you continue it by typing. A voice request or another tab can change the active conversation on the host without changing this tab’s selection. To refresh the list, hide and reopen it.

## Talk and Echo

With memory sharing on, Talk and the Echo share one voice conversation. Ask about a trip to Venice, switch to a recipe, then ask about train tickets. All three messages stay together, even if you change devices or restart the host.

- Every voice message starts a new 30-minute countdown. At 30 minutes of silence, the next message starts a fresh conversation.
- Say “Start a new conversation” to start fresh immediately. This also cancels a pending spoken approval.
- Typing in Chat leaves the voice countdown alone, even if you open the voice conversation in **Saved chats**.

## Conversation & memory

Open **Franki configuration → Conversation & memory** to change when inactive conversations leave **Saved chats**. Enter a whole number, select minutes, hours or days, then save. The default is six hours. You can also [ask Franki](settings.md) to set the chat archive timeout. A shorter archive period can end a voice conversation before its 30 minutes are up.

- **Active** identifies the most recently used conversation on the host. Its title and archive deadline appear in **Memory**. Franki starts with a neutral title and updates it when a background summary is available.
- **Dormant** conversations remain available in **Saved chats** until their own archive deadlines. For example, after an hour away you can still open the Venice conversation and type a follow-up with the default settings.
- **Archived** conversations remain searchable. Shortening the timeout can archive conversations immediately. Lengthening it later cannot reopen them.

## Ask about a past discussion

Try “What did we decide about the greenhouse yesterday?” Franki can search earlier exchanges by subject or date, then read a match and the messages around it. The answer stays in your current conversation. A search cannot resume an unfinished task or restore approval for an action.

Franki automatically includes relevant learned knowledge. Only the current conversation supplies working history, including summaries, pending tasks and recent complete exchanges. The provider’s context window, available tools, request and space for the reply determine how much fits.

## Resuming unfinished work

With memory and file sharing enabled, unfinished edits stay with their original conversation. Use “check again” in that conversation or open it in **Saved chats** and type a follow-up. A new conversation starts without the previous task. Approve actions on the original connection within 60 seconds.

If Franki needs more information before changing something, answer her question in the same conversation. For example, if she asks where a new field belongs, you can say “A column in the Devices table. Leave the cells blank.” A simple “try again” repeats an outstanding question. For other blocked tasks you can say “Okay, try again.” Franki keeps the original assignment and includes the previous failure and your clarification on the retry. The specialist still needs fresh evidence and any required approval. If a change may have already run, use “check again” to verify it first.

Franki keeps task progress in memory. Expiration, forgetting a supporting exchange, changes to sharing or connection settings, and restarting the host can discard it. After a restart, continue an eligible voice thread or select the conversation in **Saved chats**. Franki can use a recent request in the selected conversation to identify the integration and inspect the current resource. Give the exact name or ID again if needed. Previous replies cannot establish whether a change succeeded.

## What Franki learns

Say “I prefer green tea in the morning.” After Franki finishes speaking, give the background worker time to process it. Try “What tea do I prefer?” and “How do you know?” To correct it, say “Actually, I prefer black tea in the morning now, instead of green tea.”

The reply provider can receive completed exchanges and related knowledge for summarization and extraction. These extra requests can incur charges. Franki looks for facts, preferences, relationships, decisions, project information and commitments. Each automatic entry links to supporting exchanges. Repetition can add evidence, a clear correction can replace an older entry, and conflicting information can be marked uncertain. Review sources before relying on a memory. Models can miss details or misinterpret a statement. Avoid sharing secrets.

Turning off memory sharing disables conversation continuity, memory lookups, automatic learning and indexing. Franki still keeps a local archive. A private exchange remains unavailable to automatic recall. Eligible background jobs can resume after restart. Completed tool names and observed file changes can accompany eligible history. Messages, transcripts and replies may contain private data.

## Semantic search

This feature starts disabled. Ordinary keyword searches need no external service.

1. Open **Franki configuration → Semantic search**. Choose **Ollama** or **OpenAI-compatible**. Enter the base URL, such as `http://127.0.0.1:11434` for Ollama or an endpoint ending in `/v1` for OpenAI-compatible services. Remote credentials require HTTPS.
2. Enter an embedding model or use **Load models**. A listed chat model may lack embedding support. Supply a separate API key if required. A blank key retains the saved credential only for the same provider and server.
3. Choose **Test connection** to send a fixed test phrase and detect dimensions. Enable semantic search and **Save settings** to authorize queries and eligible new data. This leaves the reply model and its credentials unchanged.
4. Review **Index status**. Changes to the model or endpoint select a separate index. **Rebuild index** recreates eligible vectors for the saved configuration. Work runs in batches and resumes after a restart.

The embedding server receives search queries and eligible exchanges, knowledge and summaries. Vectors stay in SQLite on this host. Loopback servers index eligible history automatically. For other servers, **Include eligible existing history** starts unchecked. Enabling it authorizes sending existing eligible content to the displayed destination, including during rebuilds. The date and destination are saved. Changing servers requires fresh consent. Revocation cannot retract data already sent. A local proxy can still forward data elsewhere, so use a server you trust.

## Browse memory

Sign in to the host and open **Memory**. The signed-in browser can read entries hidden from the reply provider.

- **Conversations** shows titles, lifecycle states, summaries, tasks and ordered exchanges.
- **Knowledge** shows learned information. Expand a record and follow a source link to inspect the original exchange.
- **Search** offers keyword, semantic or hybrid search. The last two send the query to the configured embedding provider when available. Hybrid combines keyword and vector rankings. Franki falls back to keywords when the provider is unavailable. Leave the query blank to browse by recency. Filter by type or the creation date on the host. Select **Summaries** in the type menu to find condensed conversation history.

Expand an exchange to inspect up to two neighboring turns on each side. Choose **Open exchange** to see a full entry. Use **Previous** and **Next** to page through results. **Debug log → Context** shows the conversation ID prefix, inactivity periods, history size and knowledge matches. Select **DEBUG+** for included recording and knowledge IDs. Look under **Tools** for explicit memory searches and reads.

## Forget something

Ask “Find the saved note about my tea preference and forget it.” Review the proposed scope and [confirm](security.md) only the intended deletion. Forgetting a learned note also forgets its supporting exchanges in the archive. An exchange may contain other details. Forgetting an exchange invalidates dependent knowledge, summaries, queued work and vectors. Rebuilding the index cannot restore a forgotten record.

Normal forgetting leaves the original files. To remove source files too, ask Franki to forget the exchange and permanently delete the original chat message or the original recording and transcript. Check that the confirmation mentions both operations. Franki rechecks the files before deletion. Neither operation removes audit records, generated reply files, backups, copies already sent to a provider or independent mentions in other conversations. See [storage and recovery](operations.md).

## Use a separate local MCP client

For trusted integrations only, the local memory server provides `remember_memory`, `search_memory`, `read_memory` and `forget_memory` over standard input and output. Search by keyword or filter by day and kind. Use the returned IDs to read nearby turns and supporting sources.

```sh
uv run --no-sync python -m franki.memory_mcp --database .local/memory.sqlite3
```

An independent client with database access operates outside Franki’s chat and voice confirmation flow. Stop it before backing up or restoring the database.
