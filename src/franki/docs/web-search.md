# Web search and privacy

Web search starts **off**. franki can look up public information and read individual pages through a search service you choose. The same settings apply to **Chat**, **Talk** and the paired Echo. Searching your local memory or looking up franki’s documentation uses separate tools.

**Running the reply model locally does not make a remote search private.** A search can reveal details from your question or conversation. Choose **Confirm** to review outgoing calls. Avoid private links, names, account details and secrets.

[Skill discovery](skills.md) works independently of this switch. A skill search sends terms to skills.sh. Previewing a remote skill downloads its public repository from GitHub.

## Where your data goes

| Step | Who receives what |
| --- | --- |
| Type or speak | For voice requests, Whisper transcribes audio on the host. Your [reply model](providers.md) receives the message or transcript, character prompt and eligible context. A remote reply model receives this even if you decline the search. |
| Discover tools | With external sharing on, franki contacts configured MCP servers to list tools during live requests, even when no tool is allowed. Review tools, refreshing the list and enabling search also contact the selected server. It receives connection information, client metadata and its configured credentials. Listing tools sends no search terms or recording. |
| Search | The model writes a query. franki sends it to the selected MCP service, with a result count and a search objective derived from the query when supported. For example, it might send “Chevrolet S10 regular cab payload and truck bed dimensions”. A single question may generate multiple queries. |
| Read a page | franki checks that the URL came from the current request or a search result in this turn. The MCP service receives the full URL, including any query parameters, and may fetch it from another site. A link can contain an access token or identify you. Only use public URLs. |
| Answer | franki passes returned snippets, page text and tool responses to the reply model. The model can use that evidence to answer or request another lookup. Chat displays the answer. For voice, Piper generates speech locally for playback in your browser or on the Echo. |

The web tools have no audio or conversation-history field. The model chooses the text of each query and URL, so either can include information from the conversation. franki asks the model to keep private details out of searches. This is not a redaction guarantee. MCP services may forward requests, retain data or charge per call. Review your provider’s terms and account limits before granting access.

## Set up an MCP search provider

1. Open **franki configuration → Memory & MCP tools → External servers**. Add or select your trusted HTTP MCP server. Use HTTPS for remote credentials. Review the service’s handling of redirects and page access. franki relies on the MCP service to fetch pages. Save changes with **Save MCP servers**.
2. Choose **Review tools**. Read the descriptions and identify a public search tool and, optionally, a page reader. Choose **Confirm** to review outgoing queries and URLs or **Allow** for immediate calls. Leave unrelated tools on **Deny**. Choose **Save permissions**. Permissions take effect immediately, including for ordinary MCP access.
3. Under **Web search**, check **Enable web search** and choose the saved MCP server. Select the search tool and optional page reader. **Refresh tools** reloads the catalog. The list checks argument names and types only. Verify what the tool actually does before selecting it.
4. Choose **Results per search** from 1 to 10. The default is 5. franki requests that count where supported and limits lists of results. A server returning free text may supply a different number. This setting does not cap the number of calls or their cost.
5. Choose **Save web search**. Keep **Provider privacy → Share file contents and external tool results** on for external tools to run.

For example, if your Exa server offers `web_search_exa` and `web_fetch_exa`, choose those for search and reading respectively. franki supplies the objective and sends a single URL in the reader’s URL list. Other servers can use common fields such as `query` or `q` and `url` or `urls`. Tools requiring extra unsupported fields are omitted. You can leave the reader set to **None** for search results only.

You can also [ask franki](settings.md) “Which service is configured for web search?” or “Which search tools are available right now?” The first checks saved settings. The second needs a connected integration and file sharing. Changes through franki require approval. Turning off web search leaves individual MCP grants in place.

## Check a request

Ask “Look up the payload and bed dimensions of a Chevrolet S10 and tell me which model year you used.” If franki or the server asks for approval, check **Debug log → Confirmations** for the proposed tool and arguments. In Chat, choose **Approve** or **Cancel** in the requesting tab. For voice, wait for the prompt to finish and say “Yes” or “Cancel” on the same device. A spoken preview may be shortened. If you cannot verify what will be sent, cancel the request. Check the sources and calculations before relying on an estimate. A successful tool call only confirms that the service responded.

Under **Debug log → Latest request**, check for a completed call to the selected server and tool. A local `tool_search` event only means franki looked for available tools. If a lookup fails, check the connection, credentials, individual tool permissions and provider sharing. Refresh the tool list after a server upgrade. Ask a fresh question because retrying a saved recording skips tools.

## Turn off search and manage records

Clear **Enable web search** and save. This disables the mapped tools in live conversations and keeps their mapping. It does not revoke the server’s permissions. For a full revocation, set the tools to **Deny** and choose **Save permissions**. Remove the server and save to stop catalog requests to it. Other servers and [computer commands](tools.md) can independently use the network.

franki stores MCP credentials in the owner-only settings file, unencrypted. It uses them to connect to the saved service. The search tool description shown to the model contains no saved credentials. Normal tool traces record tool names and outcomes. The pending approval can display full arguments. Messages, recordings, transcripts, replies and conversation memory may include search terms, URLs or facts from results. These can appear in future model context under your sharing settings. Review [retention and storage](operations.md) and [memory controls](memory.md). Changes on this host cannot recall data already sent to a service.
