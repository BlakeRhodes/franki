# Computer and MCP tools

The host runs local tools under the Linux user running Franki. Speak through the paired Echo or use **Talk** in a signed-in browser on the host. The administration page stays on the host.

## How Franki chooses tools

Franki checks connected tools and permissions at the start of a request. She sends the model a small set of common tools plus likely matches for your request. Naming an integration, such as “Search my Obsidian vault for garden notes,” helps narrow the selection. Related tools for a workflow such as revising a report can load together.

If a tool is missing, Franki can use `tool_search` to search the permitted catalog locally. Each search uses one tool attempt and returns up to five matches. The model can use them on its next request. Discovery never runs the selected actions or changes their permissions. Searches can add a round trip.

In **Debug log**, look for the available tool count at connection time and the selected count on each model request. The selected count includes discovery when present. Schema token counts are local estimates. They exclude the conversation, instructions and tool results.

See [Feature flags](development.md) for specialist routing and comparisons.

## Ask Franki about the guides

With a tool-capable model, Franki can use `docs__lookup` during a live conversation. She can list the guides, search for up to three matching sections or read a whole guide. The tool can only read the bundled guides. It cannot check your current settings or follow links.

Try “Check your documentation for the Echo button controls.” This works with computer tools and all three sharing options off. The selected model can receive the guide text. Look for `docs.lookup` in **Debug log** to check whether Franki consulted the guides.

## Managed research reports

Try “Prepare a report for me on the AI innovations in the year 2026.” Enable web research, result sharing and at least one of **OpenAlex**, **arXiv** or **Crossref** in a direct search mode. Franki recognizes common English requests for new reports on any subject. Ordinary questions, revisions, recognized source-specific requests and general-search-only configurations keep the usual tool selection.

In **Web research → Report research method**, select a method and click **Save web settings**. Wait for publication before changing methods. All three methods use the selected reply model, enabled sources, private workspace, citation checks and readback before publication.

**Hybrid** gives each subject to a fresh LangChain researcher. Franki matches quotes to sources and checks each section before publication. The checker can look up missing evidence, recalculate comparisons and correct or remove individual claims. It can still miss errors. Both LangChain methods can increase API charges.

**LangChain Deep Research (experimental)** uses LangChain Deep Agents. The editor delegates questions to researchers, reviews their findings and writes the report. The editor decides when to seek more evidence. The research tools use the same rules for abstract filtering and duplicate formats described below.

**Franki research graph** is the default and follows these stages.

1. Franki plans distinct subjects from the request. A focused question may need only one. For each subject, Franki sends public keywords to the highest-priority enabled resource of each supported kind in parallel. These are OpenAlex, arXiv, Crossref and Wikipedia. Date bounds apply to OpenAlex and arXiv. This step makes no automatic general search.
2. Franki can follow links, select a named source for a narrower query or read PDF passages. A failed source leaves the other results available. After a search returns HTTP 429, the graph skips further direct searches of that source for this request.
3. Franki uses paper titles and links for discovery. Academic search abstracts and recognized abstract pages stay out of the report context. Only retrieved page text and PDF passages can support findings. A paper’s own abstract remains part of its text. For each identifiable work, the first format that returns readable text (HTML or PDF) is used throughout the request. A failed download or empty extraction leaves the other format available. Matching uses known source links, redirects, DOIs and arXiv IDs. Unlinked copies can escape detection.
4. The graph requires a new search with different keywords when a subject has no support, fewer than two distinct works beyond Wikipedia, or only opening PDF pages (pages 1–2) beyond Wikipedia. It carries earlier findings forward. Several pages of one PDF count as one work. These checks flag possible gaps. Page numbers alone cannot identify a results section.
5. Franki checks the findings and limitations for each subject against the original request. She can revisit a weak subject or add a missing one before writing. There is no fixed paper count. Any weakness left after follow-up requires a visible explanation. A report needs at least one supported finding.
6. Franki uses the planned subjects as headings and adds a synthesis for multi-subject reports when space permits. She writes in private, reads back the full text and checks for missing references. Revisions require another readback. The checks establish that selected sources are cited. They cannot establish that every claim is true or that two publications are independent.

The host queues reports individually. After acknowledgment you can keep talking or disconnect. Ask “Is my report ready?” or follow its ID above the tabs. Use **Stop** to cancel. Franki announces completion on the original connection when idle. After reconnecting, use **Open** to read the report in **Files**.

## Save an answer in Files

Ask “Make a Markdown checklist for a weekend camping trip.” Franki can also save detailed comparisons, instructions, reports and code automatically. The model decides when a document would help. For a spoken explanation, say “Explain it aloud without making a file.”

After saving, Franki gives a short spoken answer. Sign in on the host and open **Files** to read the newest document, select an older one or **Download .md** for the original Markdown. Use **Refresh** if the tab was open when Franki finished. The preview disables raw HTML and image loading. Review links before following them, especially in research results.

Each request has its own private temporary directory. Franki writes sections there and reads back the assembled Markdown before publishing it. She clears the temporary files after publication or when the request ends, including after an interruption. Only the finished document appears in Files. Each document can be up to 1 MiB. These tools work with computer tools off and never overwrite an existing document.

With file sharing enabled, ask “Find my report on camping stoves. Expand the fuel comparison and save a new revision.” Franki can search by title across conversations and read the selected document in parts. Each revision gets a new file. Franki selects the original before starting web research.

For deep research, enable [web research](web.md). Ask “Investigate recent work on speech recognition. Read the original papers and compare their methods and limitations.” Franki can download permitted PDF papers, search their text and cite retrieved pages. You can also ask to download an individual paper. Franki saves a short source note in Files. Follow the original link to see figures and check the text against the paper.

Look for caveats alongside the findings they affect. See [storage and recovery](operations.md) for retention.

## Working sounds and why Franki grumbles

Franki may play a short, wordless grumble while you wait for a live reply. The default delay is **three seconds from the end of recording**. Grumbles stop for a reply, a confirmation or a new recording. The clips play locally and stay out of the transcript.

To interrupt Franki during a grumble, tap **Talk** in the browser or the front button on the Echo. The same tap starts a recording. Wait for **Listening…** or the red light before speaking. A new recording replaces the current foreground request. A command already running can finish, but Franki stops taking further steps on that request. Wait for spoken replies to finish.

Under **Franki configuration → Working sounds**, switch grumbling on or off, set the volume (default 40%) and choose a delay of 1–30 seconds. **Frequency** sets the gap between clips. Choose **Normal** (6–12 seconds), **Occasionally** (12–22 seconds) or **Often** (4–7 seconds). Changes save automatically. Choose **Preview in browser** to hear a clip at the selected volume without connecting an Echo or granting microphone access. **Preview on Echo** plays on an idle Echo with [compatible firmware](firmware.md).

## Follow or interrupt a long request

Keep the browser voice tab open or the Echo connected for foreground requests. **Debug log → Tools and sources** shows source lookups. Check the report for supporting links and limitations.

A new recording replaces the foreground request. Queued reports continue. Closing the voice session or saving provider or permission settings can interrupt work. An action already dispatched can finish. Check Files and any changes before asking again. Only finished documents appear in Files.

## Enable or disable computer access

Open **Franki configuration → Memory & MCP tools → Enable computer tools**. This switch is on by default and saves immediately. It affects subsequent dispatches. Built-in memory and separately configured MCP services have their own permissions.

**The shell has the full permissions of the account running Franki.** It can use the network, files, programs, desktop services and credentials available to that account. Anyone with access to the paired Echo or signed-in browser can request commands. Enable this only with a trusted device, users and reply provider. [Review the risks and approval rules](security.md).

## What you can ask

Franki has one built-in computer tool. The model calls `computer__run_command` and the log shows `computer.run_command`. It passes the command unchanged to your shell. You can ask for a particular command, a script or a result. Settings, saved memories, bundled guides and separately connected MCP services have their own interfaces.

| Request | Example command | When it runs |
| --- | --- | --- |
| “What time is it?” | `date` | Immediately |
| “Who am I?” | `whoami` | Immediately |
| “List my home directory, including hidden names.” | `ls -la ~` | Immediately |
| “Read groceries.” | `cat -- groceries` | Immediately |
| “Create a note called groceries with the word milk.” | `printf '%s\n' milk > groceries` | Immediately for a new file. Replacing a file requires approval. |
| “Create a new note with 50 hot dog emojis.” | `python3 -c 'print("🌭" * 50, end="")' > hotdogs.md` | Immediately for a new file |
| “Rename groceries to shopping.” | `mv -- groceries shopping` | After approval |
| “Delete shopping.” | `rm -- shopping` | After approval. Franki keeps no recovery copy. |

For a destructive command, listen to the proposed action. The live **Debug log → Confirmations** line shows the full command and working directory. [Approve or cancel](security.md) using the same browser tab or Echo that requested the action. Approval covers that exact command once, including any operations combined in it. A change to a checked file, directory or setting can invalidate the request.

## How the shell runs

Each call starts a fresh, noninteractive shell with `-c`. Franki uses `$SHELL`, falling back to the account’s login shell and then `/bin/sh`. The starting directory defaults to home. Set `working_directory` to another directory by absolute path, relative to home or with `~/`. Commands can work across folders, links and mounted drives. Changes to shell variables and the current directory last for one call.

Programs inherit the receiver’s environment and privileges. For example, a Python script can write files directly, even when its output paths are calculated at runtime. Linux permissions, mount options and access to services still apply. Shell startup files, aliases and environment variables may differ from an interactive terminal. The command receives no interactive input. Franki cannot answer a terminal password prompt.

Franki checks common shell operations and asks the model to flag destructive commands. These checks decide when to request [spoken approval](security.md). They do not limit what a running program can do. A script or computed path can have effects Franki cannot anticipate. For a follow-up, a literal filename helps Franki identify and verify what changed.

The shell operates on the original files. Host file watchers see changes as they happen. Linux auditing can record executed programs and system calls according to your host configuration. Franki does not add commands to your interactive shell history. Franki’s persistent security log omits command text and output.

For scripts, the model can supply up to 32 literal output paths in `write_paths` on the same shell call. Franki uses these for overwrite checks and to track observed changes. With result sharing on, Franki looks for a separate read of detected new or modified files before reporting success. For example, she can count the characters in the new emoji file. A successful read still needs to match the request. Calculated filenames and unfamiliar commands can escape detection.

The default timeout is 30 seconds, adjustable from 1 to 3,600 seconds per call. A timeout or cancellation stops the command’s process group. Prior changes can remain, and detached jobs can continue. Check the result before repeating a command.

Franki retains up to 32 KiB each of standard output and standard error. [Provider privacy](providers.md) controls whether the model can receive command output. Franki can speak up to 500 characters of private output locally.

## Connect an external MCP server

Franki includes the `memory`, `computer`, `docs`, `files` and optional [web research](web.md) servers. To add another service, set up its MCP server separately and get its Streamable HTTP endpoint.

1. Under **Memory & MCP tools**, choose **Add MCP server**. Enter a unique name, final Streamable HTTP endpoint and optional bearer token. The names `computer`, `memory`, `docs`, `files` and `web` are reserved.
2. Use HTTPS for remote services. Bearer tokens require HTTPS outside loopback. Credentials in URLs, query strings and redirects are unsupported. Select **Save MCP servers**.
3. Choose **Review tools**. Read the descriptions and set each permission. **Deny** is the default. **Confirm** requires a separate spoken approval. **Allow** permits immediate calls. Choose **Save permissions** and check **Enabled external tools**.

Permissions apply to each server and tool name. On every external server, Franki blocks `activate_tool` and `activate_tools`. It requires at least **Confirm** for `fetch`, `run_command`, `write_file`, `move_file`, `trash_file` and `forget_memory`. Other tools can change or delete data immediately if you choose **Allow**. Review what each tool does before granting access.

Changing a server’s name or URL clears its grants and requires re-entering the token. For an unchanged endpoint a blank token field preserves the saved token unless explicitly removed. Turning off [file sharing](providers.md) pauses external tools.

### Example with an external Obsidian MCP server

This example assumes you already run a separate MCP server for your Obsidian vault. That server supplies the vault tools. Franki uses the same connection and permissions as it does for any other external server.

1. Follow the steps above using your server’s endpoint. You can choose any available name, such as `obsidian`.
2. Set the search and read tools you need to **Allow**. Leave the rest on **Deny** and save the permissions.
3. Ask “Search my Obsidian vault for garden notes.” Check `franki.tools` in the log to see which tool ran.

The vault stays separate from [Franki memory](memory.md).
