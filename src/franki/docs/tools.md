# Computer and MCP tools

The host runs local tools under the Linux user running Franki. You can speak a request from another room through the paired Echo. The administration page stays on the host.

## Ask Franki about the guides

Try “How do I back up Franki?” or “What does the cyan light mean?” With a tool-capable model, Franki can use `docs__lookup` to search these guides or read a whole guide during a live conversation. The tool can only read the bundled guides. It cannot check your current settings or follow links.

This works without computer tools, file sharing or a separate MCP service. The selected model can receive the guide text. Look for `docs.lookup` in **Debug log** to check whether Franki consulted the guides.

## Working sounds and grumbles

Franki plays a short, wordless grumble if a live reply takes about three seconds. She varies the clips and leaves a gap of six to twelve seconds between them. **Hold the front button during a grumble to interrupt it and start a recording.** Wait for red before speaking. A new recording takes priority over the previous foreground reply. Any changes already made remain in place.

Under **Franki configuration → Working sounds**, change the volume, delay or frequency, switch grumbling off or select **Preview on Echo** while the device is idle. The default volume is 40%. The sounds are stored locally. They stop for speech, a confirmation, a new recording or a switch to background work. They never count as a reply or enter the transcript. The Echo needs [firmware that supports interruptible playback](firmware.md).

## Background tasks and spoken progress

Say “Count the files in my home folder in the background.” You can ask another question while the task runs. Franki also moves long live requests into the background after about **15 seconds** if a slot is free. Up to two background tasks can be active at a time. Franki announces the task number, gives brief spoken progress when it changes about once a minute, and speaks the result when the Echo is free. Short tasks can finish before the first update.

| Say | What happens |
| --- | --- |
| “What are you working on?” | Hear task numbers, states and progress. |
| “Pause task one.” | Pause before the next step. An active command can finish. |
| “Resume task one.” | Check the saved request and observed progress before continuing. |
| “Cancel task one.” | Stop further work and interrupt a running shell command. Changes already made can remain. |

With one task, “Pause it” or “Cancel that” works. With several, give the task number. A pending [confirmation](security.md) takes priority. Approving one step lets Franki continue the original request and check the result. Each additional destructive action needs its own approval. If you decline, the pending action is discarded.

A disconnect, restart or settings change pauses background work. Ask for status after reconnecting, then explicitly resume the task. Franki needs access to the original exchange with the same sharing permissions. If a step was interrupted and its outcome is unknown, check the affected files or service, cancel the old task and give a fresh request. **Retry latest** has no tool access.

## Enable or disable computer access

Open **Franki configuration → Long-term memory and MCP tools → Enable computer tools**. This switch is on by default and saves immediately. It affects subsequent dispatches. Built-in memory and separately configured MCP services have their own permissions.

**The shell has the full permissions of the account running Franki.** It can use the network, files, programs, desktop services and credentials available to that account. Anyone who can use the paired Echo can request commands. Enable this only with a trusted device, users and reply provider. [Review the risks and approval rules](security.md).

## What you can ask

Franki has one built-in computer tool, `computer.run_command`. It passes the command unchanged to your shell. You can ask for a particular command, a script or a result. Settings, saved memories, bundled guides and separately connected MCP services have their own interfaces.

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

For a destructive command, listen to the proposed action. The live **Debug log → Confirmations** line shows the full command and working directory. [Approve or cancel](security.md) using the paired Echo. Approval covers that exact command once. A change to a checked file, directory or setting can invalidate the request.

## How the shell runs

Each call starts a fresh, noninteractive shell with `-c`. Franki uses `$SHELL`, falling back to the account’s login shell and then `/bin/sh`. The starting directory defaults to home. Set `working_directory` to another directory by absolute path, relative to home or with `~/`. Commands can work across folders, links and mounted drives. Changes to shell variables and the current directory last for one call.

Programs inherit the receiver’s environment and privileges. For example, a Python script can write files directly, even when its output paths are calculated at runtime. Linux permissions, mount options and access to services still apply. Shell startup files, aliases and environment variables may differ from an interactive terminal. The command receives no interactive input. Franki cannot answer a terminal password prompt.

Franki checks common shell operations and asks the model to flag destructive commands. These checks decide when to request [spoken approval](security.md). They do not limit what a running program can do. A script or computed path can have effects Franki cannot anticipate. For a follow-up, a literal filename helps Franki identify and verify what changed.

The shell operates on the original files. Host file watchers see changes as they happen. Linux auditing can record executed programs and system calls according to your host configuration. Franki does not add commands to your interactive shell history. Franki’s persistent security log omits command text and output.

For scripts, the model can supply up to 32 literal output paths in `write_paths` on the same shell call. Franki uses these for overwrite checks and to track observed changes. For example, after writing 500 emoji, Franki can run a separate command to count the characters. A successful check still needs to match the request. Calculated filenames and unfamiliar commands can escape detection.

The default timeout is 30 seconds, adjustable from 1 to 3,600 seconds per call within the task deadline. A timeout or cancellation stops the command’s process group. Prior changes can remain, and detached jobs can continue. Check the result before repeating a command.

Franki retains up to 32 KiB each of standard output and standard error. [Provider privacy](providers.md) controls whether the model can receive command output. Franki can speak up to 500 characters of private output locally.

## Connect an external MCP server

Franki includes the `memory`, `computer` and `docs` servers. To add another service, set up its MCP server separately and get its Streamable HTTP endpoint.

1. Under **Long-term memory and MCP tools**, choose **Add MCP server**. Enter a unique name, final Streamable HTTP endpoint and optional bearer token. The names `computer`, `memory` and `docs` are reserved.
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
