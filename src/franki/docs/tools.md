# Computer and MCP tools

The host runs local tools under the Linux user running Franki. You can speak a request from another room through the paired Echo. The administration page stays on the host.

## Ask Franki about the guides

Try “How do I back up Franki?” or “What does the cyan light mean?” With a tool-capable model, Franki can use `docs__lookup` to search these guides or read a whole guide during a live conversation. The tool can only read the bundled guides. It cannot check your current settings or follow links.

This works without computer tools, file sharing or a separate MCP service. The selected model can receive the guide text. Look for `docs.lookup` in **Debug log** to check whether Franki consulted the guides.

## Enable or disable computer access

Open **Franki configuration → Long-term memory and MCP tools → Enable computer tools**. This switch is on by default and saves immediately. It affects subsequent dispatches. Built-in memory and separately configured MCP services have their own permissions.

The computer service requires a working systemd user manager, cgroup v2 CPU, memory and process limits, Bash, `setpriv` and [Bubblewrap](https://github.com/containers/bubblewrap) with user namespaces. On Debian or Ubuntu the relevant packages include `util-linux` and `bubblewrap`. Check from the same user session that runs Franki.

```sh
systemctl --user status
cat /sys/fs/cgroup/cgroup.controllers
ls /usr/bin/systemd-run /usr/bin/setpriv /usr/bin/bwrap /bin/bash
/usr/bin/bwrap --help | grep -E -- '--disable-userns|--bind-fd|--ro-bind-fd'
```

Look for `cpu`, `memory` and `pids` and all three Bubblewrap flags. To test the actual isolation requirements from the project root, run Franki’s probe. It starts a short-lived user service and runs `true` inside the sandbox.

```sh
uv run --no-sync python -c 'import asyncio, pathlib; from franki.executor import require_isolation; asyncio.run(require_isolation(pathlib.Path(".local"))); print("Computer isolation available")'
```

If the probe fails, check the user manager, installed versions and distribution restrictions on namespaces. Leave computer tools off until the probe succeeds. Franki does not fall back to an unrestricted shell.

## What you can ask

Franki has one built-in computer tool, `computer.run_command`. Every request to operate the host goes through a fresh, noninteractive Bash process. Franki passes the selected command to Bash unchanged. Settings, saved memories, bundled guides and separately connected MCP services have their own interfaces.

| Request | Example command | When it runs |
| --- | --- | --- |
| “What time is it?” | `date` | Immediately |
| “Who am I?” | `whoami` | Immediately |
| “List my home directory, including hidden names.” | `ls -la ~` | Immediately |
| “Read groceries.” | `cat -- groceries` | Immediately |
| “Create a note called groceries with the word milk.” | `printf '%s\n' milk > groceries` | Immediately for a new file. Replacing a file requires approval. |
| “Rename groceries to shopping.” | `mv -- groceries shopping` | After approval |
| “Delete shopping.” | `rm -- shopping` | After approval. Franki keeps no recovery copy. |

For a destructive command, listen to the proposed action. The live **Debug log → Confirmations** line shows the full command and working directory. [Approve or cancel](security.md) using the paired Echo. Approval covers that exact command once. A change to a checked file, directory or setting can invalidate the request.

## How the shell runs

The working directory defaults to the home of the Linux account running Franki. Each call can choose another eligible directory. Ask Franki to work in the folder containing your files. A change of directory or a shell variable lasts for one call.

Bash and its programs operate directly on the host files. A host file watcher can see a creation or deletion as it happens. Linux auditing can record program executions and system calls according to the host's configuration. The shell starts without interactive profiles, aliases or terminal history. Franki's own persistent security log omits command text and output.

A command can change a file before it exits. Failure, timeout and cancellation do not roll those changes back. Check the result before repeating a command.

## What the sandbox does

Bubblewrap gives Bash access to the selected working directory. It blocks access to the host network, desktop session, agent sockets and privilege escalation. The directory is mounted from the host. The shell has private temporary space.

- Select a directory under home. A recognized `~/src` alias can also select a project outside home. Franki excludes its own checkout, data directory, hidden paths, common credential names and browser profiles. Directory listings can show protected names. Name filters cannot detect secrets inside ordinary documents.
- Existing subdirectories have to be selected as a working directory for a separate call. Keep changes in a single folder. Use literal filenames. The worker checks regular files and rejects linked or protected targets.
- Franki checks the Bash syntax for changes to existing files. Unrelated existing files remain read-only. Commands with no recognized write target run with a read-only working directory. Use direct commands with literal targets for changes. Franki rejects combinations that would give a nested shell or an unrecognized program write access.
- Each call runs in a systemd user service limited to one CPU's worth of time, 512 MiB of memory and 48 tasks. The timeout defaults to 30 seconds and allows 1–120 seconds. The service has five extra seconds for setup and cleanup.
- Each output stream retains up to 32 KiB. [Provider privacy](providers.md) controls whether the model can receive command output. Franki can speak up to 500 characters of private output locally.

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
