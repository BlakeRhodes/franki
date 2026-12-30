# Computer and MCP tools

The host runs local tools under the Linux user running franki. Use **Chat** or **Talk** in a signed-in browser on the host or [a phone over WireGuard](install.md), or speak through the paired Echo.

See [Web search and privacy](web-search.md) to connect a search provider and review what it receives.

## How franki chooses tools

franki checks connected tools and permissions at the start of a request. She sends the model a small set of common tools plus likely matches for your request. Naming an integration, such as “Search my Obsidian vault for garden notes,” helps narrow the selection.

If a tool is missing, franki can use `tool_search` to search the permitted catalog locally. Each search uses one tool attempt and returns up to five matches. Discovery never runs the selected actions or changes their permissions. Searches can add a round trip.

When an external specialist has limited context, franki makes room for recent results by sending fewer tool definitions. She prioritizes the strongest matches from each new search and can look up an omitted tool again by name. **Debug log** shows when the selection shrinks.

franki gives each specialist a written assignment with the objective, target, operation, relevant context, constraints, success criteria and verification steps. The specialist receives the assignment and current task details without the full conversation. franki checks tool results before reporting success. An assignment never grants permission to run a tool.

In **Debug log**, look for the available tool count at connection time and the selected count on each model request. The selected count includes discovery when present. Schema token counts are local estimates. They exclude the conversation, instructions and tool results.

See [Feature flags](development.md) for specialist routing and comparisons.

## PyCharm project discovery

Open your project in PyCharm. Give `get_project_modules` **Allow** access and ask “Which modules are in the current PyCharm project?” franki checks open projects before supplying `projectPath`. With several open, name one or answer the numbered question in Chat or by voice. franki checks the selection again on reconnect. A closed project requires a fresh choice.

External lookup specialists use tools marked read-only with **Allow** access. franki stops an immediate repeat of a failed external operation or three consecutive external failures. Check **Debug log → Tools** and check for partial changes before retrying.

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

The calculator handles decimal arithmetic, percentages, integer powers, parentheses, pi, square roots, absolute values, floor and ceiling. It accepts a limited expression grammar. It cannot run programs. Unit conversion uses Pint. Specify US or imperial measures when they differ. Dates default to the host’s local zone. Calendar days and elapsed hours can differ across a daylight-saving change. For a repeated hour, give the UTC offset. Text matching is case-sensitive and counts non-overlapping matches. Spoken text is counted as transcribed, including any punctuation.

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

Keep the requesting browser tab open or the Echo connected. **Debug log → Tools** shows calls to integrations and their outcomes.

In Chat, choose **Stop** to interrupt a request. For voice, a new recording replaces the current voice request. Closing the connection or changing provider settings or permissions can interrupt work. An action already dispatched can finish. Check for changes before asking again.

## Enable or disable computer access

Open **franki configuration → Memory & MCP tools → Enable computer tools**. This switch is on by default and saves immediately. It affects subsequent dispatches. Built-in memory and separately configured MCP services have their own permissions.

**The shell has the full permissions of the account running franki.** It can use the network, files, programs, desktop services and credentials available to that account. Anyone with access to the paired Echo or signed-in browser can request commands. Enable this only with a trusted device, users and reply provider. [Review the risks and approval rules](security.md).

## What you can ask

franki has one built-in computer tool. The model calls `computer__run_command` and the log shows `computer.run_command`. With the **Computer** [feature flag](development.md) enabled, the main model uses `computer__delegate` and the specialist calls `computer__run_command`. Look for a successful `computer.run_command` to verify a host command actually ran. The tool passes the command unchanged to your shell. You can ask for a particular command, a script or a result. Settings, saved memories, documentation and separately connected MCP services have their own interfaces.

| Request | Example command | When it runs |
| --- | --- | --- |
| “Run the date command.” | `date` | Immediately |
| “Who am I?” | `whoami` | Immediately |
| “List my home directory, including hidden names.” | `ls -la ~` | Immediately |
| “Read groceries.” | `cat -- groceries` | Immediately |
| “Create a note called groceries with the word milk.” | `printf '%s\n' milk > groceries` | Immediately for a new file. Replacing a file requires approval. |
| “Create a new note with 50 hot dog emojis.” | `python3 -c 'print("🌭" * 50, end="")' > hotdogs.md` | Immediately for a new file |
| “Rename groceries to shopping.” | `mv -- groceries shopping` | After approval |
| “Delete shopping.” | `rm -- shopping` | After approval. franki keeps no recovery copy. |

For a destructive command, review the proposed action in Chat or listen to the spoken prompt. The live **Debug log → Confirmations** line shows the full command and working directory. [Approve or cancel](security.md) using the same browser tab or Echo that requested the action. Approval covers that exact command once, including any operations combined in it. A change to a checked file, directory or setting can invalidate the request.

## How the shell runs

Each call starts a fresh, noninteractive shell with `-c`. franki uses `$SHELL`, falling back to the account’s login shell and then `/bin/sh`. The starting directory defaults to home. Set `working_directory` to another directory by absolute path, relative to home or with `~/`. Commands can work across folders, links and mounted drives. Changes to shell variables and the current directory last for one call.

Programs inherit the receiver’s environment and privileges. For example, a Python script can write files directly, even when its output paths are calculated at runtime. Linux permissions, mount options and access to services still apply. Shell startup files, aliases and environment variables may differ from an interactive terminal. The command receives no interactive input. franki cannot answer a terminal password prompt.

franki checks common shell operations and asks the model to flag destructive commands. These checks decide when to request [approval](security.md). They do not limit what a running program can do. A script or computed path can have effects franki cannot anticipate. For a follow-up, a literal filename helps franki identify and verify what changed.

The shell operates on the original files. Host file watchers see changes as they happen. Linux auditing can record executed programs and system calls according to your host configuration. franki does not add commands to your interactive shell history. franki’s persistent security log omits command text and output.

For scripts, the model can supply up to 32 literal output paths in `write_paths` on the same shell call. franki uses these for overwrite checks and to track observed changes. With result sharing on, franki looks for a separate read of detected new or modified files before reporting success. For example, she can count the characters in the new emoji file. A successful read still needs to match the request. Calculated filenames and unfamiliar commands can escape detection.

The default timeout is 30 seconds, adjustable from 1 to 3,600 seconds per call. A timeout or cancellation stops the command’s process group. Prior changes can remain, and detached jobs can continue. Check the result before repeating a command.

franki retains up to 32 KiB each of standard output and standard error. [Provider privacy](providers.md) controls whether the model can receive command output. For a routine command with private output, franki can display or speak up to 500 characters locally.

## Connect an external MCP server

franki includes the `memory`, `computer`, `utilities`, `settings` and `docs` servers. To add another service, get its Streamable HTTP endpoint.

1. In **Memory & MCP tools → Add MCP server**, enter a unique name and final Streamable HTTP URL. Built-in names are reserved. Omit credentials and query strings. Redirects are unsupported.
2. For authentication, enter a **Bearer token** or choose **Add header** for each custom HTTP header. For Exa, use `https://mcp.exa.ai/mcp`, enter `x-api-key` and paste the API key as its value. Both methods require HTTPS outside loopback.
3. Choose **Save MCP servers → Review tools**. Check each description. **Deny** is the default. **Confirm** requires approval in Chat or by voice. **Allow** permits immediate calls. Choose **Save permissions** and check **Enabled external tools**.

Permissions apply to each server and tool name. On every external server, franki blocks `activate_tool` and `activate_tools`. It requires at least **Confirm** for `fetch`, `run_command`, `write_file`, `move_file`, `trash_file` and `forget_memory`. Other tools can change or delete data immediately if you choose **Allow**. Review what each tool does before granting access.

Changing a server’s name or URL resets grants and credentials and can disable [web search](web-search.md). Otherwise, blank values keep saved secrets for matching names. To delete a header, choose **Remove header** and save. Turning off [file sharing](providers.md) pauses external tools.

### Editing existing records and documents

Chat and voice use the same checks for external MCP integrations. Give the integration name, the exact resource path or ID and the section or fields to change. For example, “Update ticket T1 in tracker to closed.” Check the proposed target and values before approving.

For a supported edit, franki reads the target, submits one change under the tool's saved permission and reads the same target again. A **verified** reply means the returned content or fields matched the proposed values. Review the proposal for accuracy. Verification cannot tell whether the model understood your instructions.

- The integration needs a stable target and a matching read tool marked read-only with **Allow** permission. franki can check replacement text and simple record fields. Unfamiliar schemas, commands and other operations may lack this support.
- For a document with sections, ask to go “section by section.” franki uses the outline and a scoped replacement with a check against the prior text. Each section needs its own approval when the write tool is set to **Confirm**.
- If verification fails, stay in the same conversation and say “check again.” franki repeats only the read. Check the remote resource before requesting another edit. If the proposed edit lacks an exact read, franki stops before writing and explains what is missing. Ask for a fresh read of the named section. See [resuming unfinished work](memory.md) for switching devices and restarting.

### Example with an external Obsidian MCP server

This example assumes you already run a separate MCP server for your Obsidian vault. That server supplies the vault tools. franki uses the same connection and permissions as it does for any other external server.

1. Follow the steps above using your server’s endpoint. You can choose any available name, such as `obsidian`.
2. Set the search and read tools you need to **Allow**. Leave the rest on **Deny** and save the permissions.
3. Ask “Search my Obsidian vault for garden notes.” Check `franki.tools` in the log to see which tool ran.

The vault stays separate from [franki memory](memory.md).
