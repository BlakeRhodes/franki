# Computer and MCP tools

The host runs local tools under the Linux user running Franki. Speak through the paired Echo or use **Talk** in a signed-in browser on the host. The administration page stays on the host.

## Ask Franki about the guides

With a tool-capable model, Franki can use `docs__lookup` during a live conversation. She can list the guides, search for up to three matching sections or read a whole guide. The tool can only read the bundled guides. It cannot check your current settings or follow links.

Try “Check your documentation for the Echo button controls.” This works with computer tools and all three sharing options off. The selected model can receive the guide text. Look for `docs.lookup` in **Debug log** to check whether Franki consulted the guides.

## Working sounds and why Franki grumbles

Franki may play a short, wordless grumble while you wait for a live reply. The default delay is **three seconds from the end of recording**. Grumbles stop for a reply, a confirmation, a new recording or a switch to background work. The clips play locally and stay out of the transcript.

To interrupt Franki during a grumble, tap **Talk** in the browser or the front button on the Echo. The same tap starts a recording. Wait for **Listening…** or the red light before speaking. A new recording replaces the current foreground request. A command already running can finish, but Franki stops taking further steps on that request. Wait for spoken replies and announcements to finish.

Under **Franki configuration → Working sounds**, switch grumbling on or off, set the volume (default 40%) and choose a delay of 1–30 seconds. **Frequency** sets the gap between clips. Choose **Normal** (6–12 seconds), **Occasionally** (12–22 seconds) or **Often** (4–7 seconds). Changes save automatically. Choose **Preview in browser** to hear a clip at the selected volume without connecting an Echo or granting microphone access. **Preview on Echo** plays on an idle Echo with [compatible firmware](firmware.md).

## Run a task in the background

Include the goal and **“in the background”** in one request. Try “Count the files in my home folder in the background.” You can also say “as a background task” or “as a background job”. Wait for the task number before asking another question. Starting another recording sooner can interrupt a foreground request.

Franki can also move a live request into the background automatically. By default, new results or verified changes can trigger a move at **six model requests or nine tool attempts**. An unfinished request can also move about **15 seconds after recording ends**. No approval can be pending. The task keeps its original goal, previous results, resource use and outstanding checks. Once it moves, you can ask another question.

Up to **two** tasks can be active, including tasks waiting for approval. If both slots are busy, an ordinary request stays in the foreground. For an explicit background request, Franki asks you to pause a task or try later.

Background tasks use spoken progress updates instead of grumbles. Franki checks progress about once a minute and announces changes on the device that started the task when voice is idle. A result can replace a queued update. Short tasks may finish before you hear a task number. Look under **Debug log → Agent and working sounds** for task numbers, plan counts and checks.

A productive investigation can earn more model requests or tool attempts. Repeating the same result or rewriting a plan alone does not earn more attempts. You can change the thresholds under [Task resource limits](providers.md).

If Franki runs out of room or stops making progress, listen for a summary of what remains. When she gives you a resume command, you can continue with a fresh background allowance. Usage from previous runs stays in the task totals. A partial reply without a resume command means you should check the results before requesting more work.

## Check progress, pause, resume or cancel a task

Use the paired Echo or the **Talk** button in the browser header with a reply provider configured. Franki handles these controls locally. Replace “one” with the number Franki gave you.

| Say | What happens |
| --- | --- |
| “What are you working on?” | Hear task numbers, states and progress. |
| “What’s the status of task one?” | Hear progress for one task. |
| “Pause task one.” | Pause before the next step. An active command can finish. |
| “Resume task one.” | Check the saved request and observed progress before continuing. |
| “Cancel task one.” | Stop further work and interrupt a running shell command. Changes already made can remain. |

With one task, “Pause it” or “Cancel that” works. With several, give the task number. A pending [confirmation](security.md) takes priority over task controls. Approving one step lets Franki continue the original request and check the result when sharing allows. Each additional destructive action needs its own approval. Declining cancels the pending action and ends that task.

## Resume a background task after a restart

When a browser voice session or Echo disconnects, Franki pauses its background work and clears its pending approvals. A host restart affects both devices. Saving provider, pairing, tool, web or retention settings has the same effect. Changing **Working sounds** alone leaves both intact.

1. Reconnect and ask “List my tasks.” A paused task stays paused until you explicitly resume it.
2. Say “Resume task one.” Franki needs [memory sharing](providers.md), the original archived request and the same file, command and web sharing settings. She checks the saved progress before continuing. Any remaining destructive action needs fresh approval.
3. If a step was interrupted and may have run, Franki will refuse to resume it. Check the affected files or service, cancel the old task and give a new request for any remaining work.

[Retry latest](troubleshooting.md) generates a new answer without tool access or conversation history. For a browser recording, read the result in the log. Use the voice controls above to resume work. See [storage and recovery](operations.md) for what survives a restart.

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

The default timeout is 30 seconds, adjustable from 1 to 3,600 seconds per call within the task deadline. A timeout or cancellation stops the command’s process group. Prior changes can remain, and detached jobs can continue. Check the result before repeating a command.

Franki retains up to 32 KiB each of standard output and standard error. [Provider privacy](providers.md) controls whether the model can receive command output. Franki can speak up to 500 characters of private output locally.

## Connect an external MCP server

Franki includes the `memory`, `computer`, `docs` and optional [web research](web.md) servers. To add another service, set up its MCP server separately and get its Streamable HTTP endpoint.

1. Under **Memory & MCP tools**, choose **Add MCP server**. Enter a unique name, final Streamable HTTP endpoint and optional bearer token. The names `computer`, `memory`, `docs` and `web` are reserved.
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
