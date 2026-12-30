# Check and change franki’s settings

Ask in **Chat**, **Talk** or on the paired Echo. Changes apply to everyone using this host and survive a restart. To use the built-in settings tools, choose a [reply model](providers.md) that supports tool calls. You can also edit the same settings directly under **franki configuration** in the signed-in browser.

## What settings can franki change?

To check a saved value, ask “What’s my recording limit?” or “Which tools are allowed on my Obsidian server?” Use the integration name you saved. To compare choices, ask “Which reply models are available for OpenAI?” franki lists the built-in choices. Account access can vary.

franki can save these three preferences immediately when she recognizes a direct request. If the wording is unclear, she may ask for confirmation.

| Try asking | What changes |
| --- | --- |
| “Set your grumble volume to 30 percent.” | [Working sounds](tools.md) on Talk and Echo. You can also turn grumbles on or off, set the delay or change their frequency. Spoken reply volume stays the same. |
| “Give me five minutes to record.” | The limit for future voice recordings, from one second to ten minutes. The default is three minutes. Pause detection stays the same. |
| “Set the chat archive timeout to two days.” | How long inactive conversations stay in **Saved chats**. The default is six hours. Choose minutes, hours or days. |

Shortening the archive timeout can archive chats immediately. Extending it later cannot reopen them. A timeout under 30 minutes can also end a voice thread early. See [Saved chats and voice conversations](memory.md).

## Which settings need approval?

All other settings changes through franki require approval. Ask for one group at a time. For example, “Turn off computer tools” asks to disable shell commands while leaving other integrations alone. Review the current and proposed values before deciding.

| Group | What to check |
| --- | --- |
| [Model & character](providers.md) | Reply provider, model, Ollama address and character prompt. Check where future messages will go. |
| [Provider privacy](providers.md) | Whether the reply model may receive memory, file contents, external results and command output. |
| [Semantic search](memory.md) | Embedding provider, address, model and permission to send eligible history. Changing destinations can clear the saved embedding key. |
| [Computer access](tools.md) | Enabling this lets franki run commands with the host account’s privileges. |
| [External servers and permissions](tools.md) | Server name, URL and individual tool grants. Renaming, replacing or removing a server clears its credentials and grants and can reset web search. |
| [Web search](web-search.md) | Enabled state, service, search tool, optional reader and result count. Enabling requires compatible tools with permission. |
| [Storage and retention](operations.md) | Age limits and storage cap. Shorter retention can permanently delete existing files or audit events at cleanup. |
| [Feature flags](development.md) | How franki searches memory and selects tools for new requests. |

- In **Chat**, choose **Approve** or **Cancel** in the original tab within 60 seconds. Typing “yes” cannot approve a change.
- For voice, wait until the prompt finishes. Start a new recording on the same Talk tab or Echo and say “Yes” or “Cancel” within 60 seconds. Review long proposals under **Debug log → Confirmations**. If the details are incomplete, cancel.

Approval covers one change. franki checks the configuration again before saving. If someone saved another setting in the meantime, check the current value and ask again. After a confirmed change, franki reports the result locally and ends that request. Ask for any follow-up separately.

## Switch reply providers

1. Ask “Which models are available on my Ollama server?” or “Which OpenAI models can I choose?”
2. Name both the destination and the model in one request. For example, “Switch to OpenAI and use GPT-6.2 Sol.” For Ollama, use the exact installed model name, including its tag.
3. Check both values in the proposal. Cancel if the model or destination is wrong. After approving, send a new question and check the model shown in Chat.

A provider switch requires a different model. Choose from franki’s built-in list for OpenAI. franki rejects names on that list when switching to Ollama. Saving does not test API access, server availability or model capabilities. If replies stop, open **franki configuration → Model & character**, choose a working pair, enter any required key and select **Save settings**. The embedding model has its own settings.

## Reset a preference

Be specific about what to restore. “Reset your grumble volume to its default” restores 40%. “Restore all working sound defaults” also enables grumbling, sets a three-second delay and selects **Normal** frequency. A reset uses the factory defaults. To undo a change, ask for the previous value explicitly.

Resetting permissions for an integration removes the selected grants. Resetting the integration itself removes the saved server. To pause public searches while keeping the connection, ask franki to disable web search.

## Settings privacy and credentials

The reply model can receive settings results even when computer access and all three sharing options are off. These results can include your character prompt, server addresses, integration names, header names and permissions. Model discovery can contact saved services. Listing live external tools needs a connected server and file sharing. franki can still inspect saved grants when the server is offline.

Use the browser to enter or replace secrets. franki can check whether keys or tokens are present. The settings tools exclude their values and custom header values. Keep secrets out of prompts, URLs, chat and recordings. See [security and confirmations](security.md) for the separate risks of shell access.

Network listeners, sign-in, Echo pairing, firmware and speech model files use their own [setup procedures](install.md). There is no external settings server to install or connect.

## Connect an OAuth MCP server

Use a trusted server profile and a registered OAuth client. For Gmail, use [Google’s personal setup](https://developers.google.com/workspace/gmail/api/guides/configure-mcp-server#quick-setup). Choose **Web application**, select **Use this client for an AI-powered agent** and save `http://127.0.0.1:8766/oauth/gmail/callback` under **Authorized redirect URIs**. Download the client JSON and keep it outside the checkout.

1. Stop franki so the temporary sign-in listener can use port 8766. From the checkout, replace the example filename and run the command below.
2. Open the printed link on the host within ten minutes. Review the account and requested permissions. The Gmail profile requests read access and permission to manage drafts and send mail.
3. After sign-in, start `uv run --no-sync franki`. Under **Memory & MCP tools → Review tools**, choose permissions and save. New tools start on **Deny**. Ask “List my Gmail labels” to check access.

```sh
uv run --no-sync python scripts/connect-mcp.py scripts/gmail.json ~/Downloads/client_secret_example.json
```

For unattended use, **Allow** lets anyone using Chat, Talk or the paired Echo run the selected tools. You can also append `--allow` followed by space-separated tool names to replace the server’s grants. Omit it to preserve existing permissions on reconnect. Gmail supports `search_threads`, `get_thread`, `get_message`, `list_labels`, `list_drafts`, `get_draft`, `create_draft`, `update_draft`, `send_message`, `reply` and `forward`. For a draft edit give the exact draft ID so franki can read it back.

Google may still require a decision for a tool set to **Allow**. In Chat, check the action and choose the scope before approving. A spoken yes approves once. If Google offers **Always allow this tool**, choosing it can authorize future actions with different recipients or content. Review saved permissions in Google Workspace Studio. Treat email as untrusted input. Hidden instructions may mislead the model, and message content can reach your reply provider.

franki stores the client secret and refresh token in private settings. Access tokens refresh automatically. To disconnect, remove the saved token and save MCP servers. Revoke access with the provider separately. If Google reports `redirect_uri_mismatch`, check the project, Web client, host, port and path. Retry the printed link after saving the exact URI.

For another server, copy `scripts/gmail.json` and set the name, HTTPS endpoint, authorization and token endpoints, scopes and optional authorization parameters. Register `http://127.0.0.1:8766/oauth/NAME/callback` using that name. The client file contains `client_id` and optional `client_secret` at the top level or under `web`. Supply only profiles you trust with those credentials. This setup uses authorization code with PKCE, bearer tokens and reusable refresh tokens. The optional `readback_fields` maps tool input names to the fields returned by a read. Remove it if the names match.

## Verify a settings change

Under **Debug log → Tools**, look for the operation and its outcome. A request for approval means the change is still pending. After a successful save, ask franki to check the value or open the corresponding browser section. An unsaved form can still show your draft. Check it before saving over a recent change.

| Log entry | Purpose |
| --- | --- |
| `settings.list` | List groups and approval rules. |
| `settings.get` | Read saved values, defaults or credential presence. |
| `settings.options` | Discover models, integrations, permissions or compatible web tools. |
| `settings.update` | Change selected fields in one group. |
| `settings.reset` | Restore defaults for selected fields or a group. |

If the result is unclear, [check the log](troubleshooting.md) and read back the value before retrying. **Retry latest recording** runs without tools.
