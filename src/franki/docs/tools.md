# Computer and MCP tools

Local tools run as the Linux user running franki. Use **Chat**, **Talk** or the paired Echo. See [System monitoring and discovery](processes.md) for read-only checks.

See [Web search and privacy](web-search.md) to connect a search provider and review what it receives.

[Skills](skills.md) need individual MCP grants and confirmation for every shell command.

## How franki chooses tools

franki checks permissions and selects common tools and likely matches. Naming an integration helps narrow the selection.

For reviews, explanations and plans, franki permits inspection only. A local review can use [one-time file access](skills.md#review-files-once) without a shell. Ask explicitly to implement a change afterward.

If a tool is missing, franki can use `tool_search` to search the permitted catalog locally. Each search uses one tool attempt and returns up to five matches. Discovery never runs the selected actions or changes their permissions. Searches can add a round trip.

franki calls permitted external MCP tools directly. The reply model receives the tool results in the current conversation. The external server can ask for approval when it receives the call.

In **Debug log**, look for the available tool count at connection time and the selected count on each model request. The selected count includes discovery when present. Schema token counts are local estimates. They exclude the conversation, instructions and tool results.

See [Feature flags](development.md) for memory search and tool selection.

## PyCharm project discovery

Open your project in PyCharm. Give `get_project_modules` **Allow** access and ask “Which modules are in the current PyCharm project?” franki checks open projects before supplying `projectPath`. With several open, name one or answer the numbered question in Chat or by voice. franki checks the selection again on reconnect. A closed project requires a fresh choice.

Local files can be reviewed outside PyCharm. Give their full paths. franki blocks repeated failed reads and stops after three consecutive external failures.

## Check or change franki’s settings

Ask “What model are you using?” to check this host. Look for `settings.get` in **Debug log → Tools**. A `docs.lookup` result describes how franki works and cannot tell you which model is selected.

Try “Set your grumble volume to 30 percent.” Direct requests can change working sounds, recording duration and the archive timeout immediately. Other settings changes require [approval](security.md). The [settings guide](settings.md) covers model switches, resets and the configuration details the reply model can receive even with sharing disabled.

## Local utilities

These five utilities run on the host, require no API key or approval and work with shell commands, web search and external sharing disabled. In **Debug log → Latest request**, look for a completed call under the name in the table.

| Tool | Try asking |
| --- | --- |
| `utilities.calculate` | “What is 15 percent of 249?” |
| `utilities.convert_units` | “Convert 1,200 pounds to grams.” |
| `utilities.date_time` | “What time is it in London?” or “How many days are there between April 1 and June 1 this year?” |
| `utilities.statistics` | “What are the mean and median of 4, 5, 7 and 20?” |
| `utilities.count_compare` | “How many times does the letter r occur in strawberry?” |

The calculator supports decimal arithmetic, percentages, integer powers, parentheses, pi, square roots, absolute values, floor and ceiling. It cannot run programs. Unit conversion uses Pint. Specify US or imperial measures when they differ. Dates default to the host’s local zone. Calendar days and elapsed hours can differ across a daylight-saving change. For a repeated hour, give the UTC offset. Text matching is case-sensitive and counts non-overlapping matches. Spoken text is counted as transcribed, including any punctuation.

For example, if a hypothetical load limit is 1,200 lb and each item weighs 8.75 g, the conversion gives 544,310.844 g. Rounding the quotient down gives 62,206 whole items. This example only considers weight. The model chooses inputs, formulas and which results to report. Verify important assumptions and check the input if a number looks wrong.

**Privacy.** These tools work on their inputs and the host clock and time zone data. They make no network requests or changes to your files. franki still sends your typed message or transcript and tool results to the selected [reply model](providers.md), which may be remote. A request can also use separately configured services such as [web search](web-search.md). The local audit records the utility name and outcome. Messages, recordings, replies and [conversation history](memory.md) can contain the values you supplied.

## Ask franki about the documentation

With a tool-capable model, franki can use `docs__lookup` during a live conversation to list documentation pages, find up to three matching sections or read a page. The tool cannot check your current settings or follow links.

Try “Check your documentation for the Echo button controls.” This works with computer tools and all three sharing options off. The model can receive documentation text. Look for `docs.lookup` in **Debug log** to verify the lookup.

## Working sounds and why franki grumbles

franki may play a short, wordless grumble during a voice request. Chat stays silent. The default delay is **three seconds from the end of recording**. Grumbles stop for a reply, a confirmation or a new recording. The clips play locally and stay out of the transcript.

To interrupt franki during a grumble, tap **Talk** in the browser or the front button on the Echo. The same tap starts a recording. Wait for **Listening…** or the red light before speaking. A new recording replaces the current foreground request. A command already running can finish, but franki stops taking further steps on that request. Wait for spoken replies to finish.

Under **franki configuration → Working sounds**, switch grumbling on or off, set the volume (default 40%) and choose a delay of 1–30 seconds. **Frequency** sets the gap between clips. Choose **Normal** (6–12 seconds), **Occasionally** (12–22 seconds) or **Often** (4–7 seconds). Changes save automatically. Choose **Preview in browser** to hear a clip at the selected volume without connecting an Echo or granting microphone access. **Preview on Echo** plays on an idle Echo with [compatible firmware](firmware.md).

## Follow or interrupt a long request

Keep the tab or Echo connected unless you asked for [background work](memory.md#background-tasks). **Debug log → Tools** shows calls to integrations and their outcomes.

In Chat, choose **Stop** to interrupt a request. For voice, a new recording replaces the current voice request. Closing the connection or changing provider settings or permissions can interrupt work. An action already dispatched can finish. Check for changes before asking again.

## Enable or disable computer access

Open **franki configuration → Memory & MCP tools → Enable computer tools**. This switch is on by default and saves immediately. It affects subsequent dispatches. Built-in memory and separately configured MCP services have their own permissions.

**The shell has the full permissions of the account running franki.** It can use the network, files, programs, desktop services and credentials available to that account. Anyone with access to the paired Echo or signed-in browser can request commands. Enable this only with a trusted device, users and reply provider. [Review the risks and approval rules](security.md).

## What you can ask

Ask for a command, script or result. The model calls `computer__run_command`. Look for a successful `computer.run_command` in the log. For routine operations franki can run a fixed system utility with literal arguments and overwrite protection.

| Request | Example command | When it runs |
| --- | --- | --- |
| “Run the date command.” | `date` | Immediately |
| “Who am I?” | `whoami` | Immediately |
| “List my home directory, including hidden names.” | `ls -la ~` | Immediately |
| “Read groceries.” | `cat -- groceries` | Immediately |
| “Create a note called groceries with the word milk.” | `printf '%s\n' milk > groceries` | Immediately for a new file. Replacing a file requires approval. |
| “Create a new note with 50 hot dog emojis.” | `python3 -c 'print("🌭" * 50, end="")' > hotdogs.md` | Immediately for a new file |
| “Rename groceries to shopping.” | `mv -n -- groceries shopping` | Immediately if the destination is free |
| “In shopping change milk to bread.” | `sed -i 's/milk/bread/' -- shopping` | Immediately for a recognized text edit. No recovery copy is kept. |
| “Delete shopping.” | `rm -- shopping` | After approval. franki keeps no recovery copy. |

Name the file and text to change. Automatic edits support one literal substitution. Scripts, links and combined commands may need approval. A single copy or move can group several files going to one folder.

To review these moves and edits first, select **Memory & MCP tools → Require approval for routine moves and edits**.

Review the full command and working directory in **Debug log → Confirmations**. [Approve or cancel](security.md) in the original browser tab or on the requesting Echo. Approval covers the entire command once. A changed target or setting can invalidate it.

See [Processes and desktop](processes.md) for persistent programs, status checks, termination and opening files or URLs.

## How the shell runs

Shell commands start a fresh, noninteractive shell with `-c`. franki uses `$SHELL`, falling back to the account’s login shell and then `/bin/sh`. The starting directory defaults to home. Set `working_directory` to another directory by absolute path, relative to home or with `~/`. Commands can work across folders, links and mounted drives. Changes to shell variables and the current directory last for one call.

Programs inherit the receiver’s environment and privileges. For example, a Python script can write files directly, even when its output paths are calculated at runtime. Linux permissions, mount options and access to services still apply. Shell startup files, aliases and environment variables may differ from an interactive terminal. The command receives no interactive input. franki cannot answer a terminal password prompt.

franki checks common shell operations and asks the model to flag destructive commands. These checks decide when to request [approval](security.md). They do not limit what a running program can do. A script or computed path can have effects franki cannot anticipate. For a follow-up, a literal filename helps franki identify and verify what changed.

The shell operates on the original files. Host file watchers see changes as they happen. Linux auditing can record executed programs and system calls according to your host configuration. franki does not add commands to your interactive shell history. franki’s persistent security log omits command text and output.

Local checks cover copies, renames, literal text, archive members and exclusions, and CSV headers and rows. franki parses Python outputs up to 256 KiB for syntax without running them. Syntax alone cannot establish correctness. See **Debug log** for outcomes.

For scripts, the model can supply up to 32 literal output paths in `write_paths` for overwrite checks and verification. Optional `verification` entries add expectations for those outputs. With result sharing on, franki can request up to two read-only checks for unresolved work. franki reports any mismatch found or explains what remains unconfirmed. Checks have time and size limits. Calculated paths, unfamiliar commands and requirements the model missed can escape detection.

The default timeout is 30 seconds, adjustable from 1 to 3,600 seconds per call. A timeout or cancellation stops the command’s process group. Prior changes can remain, and detached jobs can continue. Check the result before repeating a command.

franki retains up to 32 KiB each of standard output and standard error. [Provider privacy](providers.md) controls whether the model can receive command output. For a routine command with private output, franki can display or speak up to 500 characters locally.

## Connect an external MCP server

franki includes the `memory`, `computer`, `utilities`, `settings` and `docs` servers. To add another service, get its Streamable HTTP endpoint.

For Gmail and other services that require OAuth, follow [Connect an OAuth MCP server](settings.md#connect-an-oauth-mcp-server). For a static token or API key, use the steps below.

1. In **Memory & MCP tools → Add MCP server**, enter a unique name and final Streamable HTTP URL. Built-in names are reserved. Omit credentials and query strings. Redirects are unsupported.
2. For authentication, enter a **Bearer token** or choose **Add header** for each custom HTTP header. For Exa, use `https://mcp.exa.ai/mcp`, enter `x-api-key` and paste the API key as its value. Both methods require HTTPS outside loopback.
3. Choose **Save MCP servers → Review tools**. Check each description and select a permission. Choose **Save permissions** and check **Enabled external tools**.

| Permission | What happens when franki wants to call the tool |
| --- | --- |
| **Deny** (default) | franki keeps the tool disabled. |
| **Confirm** | franki asks before sending the arguments to the server. |
| **Allow** | franki can call the tool immediately, even if it overwrites or deletes data. |

### Remember a tool approval

In Chat, review the tool and its arguments. Leave **Allow once** selected for a single call or choose **Always allow this tool on this host**, then click **Approve**. In Talk or on the Echo, say **“Yes”** for one call or **“Always allow this tool”** when franki offers that option. Choose **Cancel** or say **“Cancel”** to stop.

After a successful call, **Always allow** changes that tool from **Confirm** to **Allow**. The permission survives restarts and applies to everyone using this host, including future calls with different arguments. For example, remembering `kms.propose_knowledge` covers new submissions with other titles and sources. It leaves `kms.propose_revision` unchanged. Cancelled or failed calls leave the permission unchanged.

To ask again or revoke access, open **Memory & MCP tools → Review tools**, set the tool to **Confirm** or **Deny** and save. A server can still request its [own approval](security.md) or put a submission in a review queue.

Changing a server’s name or URL resets grants and credentials and can disable [web search](web-search.md). Otherwise, blank values keep saved secrets for matching names. To delete a header, choose **Remove header** and save. Turning off [file sharing](providers.md) pauses external tools.

### Submitting or changing data

The server defines the required fields. For example, a knowledge service can accept a title, body and sources for a new proposal and assign an ID after submission. A pending proposal still needs review before publication.

When changing an existing item, include its name or ID and the values to change. After a replacement, franki can repeat an earlier lookup of that exact record or section if the lookup used an allowed read-only tool. A **verified** reply means the returned text or fields matched the submitted values. If verification fails, say “check again” in the same conversation to repeat the read. Other tools can run without a matching lookup.

### Example with an external Obsidian MCP server

This example assumes you already run a separate MCP server for your Obsidian vault. That server supplies the vault tools. franki uses the same connection and permissions as it does for any other external server.

1. Follow the steps above using your server’s endpoint. You can choose any available name, such as `obsidian`.
2. Set the search and read tools you need to **Allow**. Leave the rest on **Deny** and save the permissions.
3. Ask “Search my Obsidian vault for garden notes.” Check `franki.tools` in the log to see which tool ran.

The vault stays separate from [franki memory](memory.md).
