# Computer and MCP tools

The host runs local tools under the Linux user running Franki. You can speak a request from another room through the paired Echo. The administration page stays on the host.

## Ask Franki about the guides

Try “How do I back up Franki?” or “What does the cyan light mean?” With a tool-capable model, Franki can use `docs__lookup` to search these guides or read a whole guide during a live conversation. The tool can only read the bundled guides. It cannot check your current settings or follow links.

This works without computer tools, file sharing or a separate MCP service. The selected model can receive the guide text. Look for `docs.lookup` in **Debug log** to check whether Franki consulted the guides.

## Enable or disable computer access

Open **Franki configuration → Long-term memory and MCP tools → Enable computer tools**. This switch is on by default and saves immediately. It affects subsequent dispatches. Built-in memory and separately configured MCP services have their own permissions.

The computer service requires a working systemd user manager, cgroup v2 CPU, memory and process limits, Bash, system Python, `setpriv` and [Bubblewrap](https://github.com/containers/bubblewrap) with user namespaces. On Debian or Ubuntu the relevant packages include `python3`, `util-linux` and `bubblewrap`. Check from the same user session that runs Franki.

```sh
systemctl --user status
cat /sys/fs/cgroup/cgroup.controllers
ls /usr/bin/systemd-run /usr/bin/python3 /usr/bin/setpriv /usr/bin/bwrap /bin/bash
/usr/bin/bwrap --help | grep -E -- '--disable-userns|--ro-bind-fd'
```

Look for `cpu`, `memory` and `pids` and both Bubblewrap flags. To test the actual isolation requirements from the project root, run Franki’s probe. It starts a short-lived user service and runs `true` inside the sandbox.

```sh
uv run --no-sync python -c 'import asyncio, pathlib; from franki.executor import require_isolation; asyncio.run(require_isolation(pathlib.Path(".local"))); print("Computer isolation available")'
```

If the probe fails, check the user manager, installed versions and distribution restrictions on namespaces. Leave computer tools off until the probe succeeds. Franki does not fall back to an unrestricted shell.

## What you can ask

| Request | Usual behavior |
| --- | --- |
| “Who am I?” or “How much disk space is free?” | System information and status need no approval. Exact shortcuts such as `whoami`, `pwd`, `uptime`, `df -h`, `free` and `ls ~` use structured operations in the default directory with the default timeout. |
| “What day is it?” or “Run date.” | Franki can check the host’s current local date, weekday, time and timezone. Plain and formatted `date` commands can run immediately. |
| “Find files with invoice in the name.” | Lists or searches eligible names. Search examines up to 10,000 entries and returns up to 100 matches. Narrow the folder if truncated. |
| “Create a file called groceries in my home folder.” | Creating an ordinary document at an unused path needs no approval. Extensionless names work. |
| “Read groceries.” | Eligible reads run immediately. If file sharing is off, Franki speaks the result locally. |
| “Rename groceries to shopping.” | Moving, trashing or overwriting an existing file requires [spoken confirmation](security.md). |
| “Create a folder called Recipes in Documents.” | A sandboxed command can create the folder automatically if it doesn’t already exist. |

Franki runs routine actions immediately with computer tools enabled. A change that removes a file from its original path or replaces its contents needs a separate approval. Use the dedicated move, trash and write tools for those changes. The command sandbox cannot change existing host files, even with an approval.

## File boundaries

Relative paths start at home. A `~/src` symlink to the recognized parent of Franki’s checkout can also expose projects there. Franki excludes its own checkout and data, hidden paths, common credential names and browser profiles. Listing hidden directory names does not grant access to their contents. Name filters cannot detect secrets in an ordinary document.

- Franki can read eligible files and create new text files anywhere in the permitted workspace. The parent folder must already exist. A filename or extension alone never grants access to a protected path.
- Reads default to 32 KiB and can request up to 1 MiB. Writes are limited to 1 MiB. Text is UTF-8. New files use mode 0600. Replacements require the exact prior content and preserve ordinary permission bits.
- File operations require regular, singly linked files. Symlinks and nested mounts are refused. Moves need an existing destination folder and unused name on the same filesystem.
- Trash moves a file into a private `.franki-trash/<id>/` at the workspace root. For recovery read `original`, check that the old path is free and move `file` back. This trash has no automatic expiry.

## Shell boundaries

Each request starts a resource-limited user service. Bash runs without host network, desktop session, agent sockets or privilege escalation. It gets up to 256 eligible read-only input files directly in the working folder. Existing subdirectories are omitted. Choose a folder containing only inputs you are willing to expose to the command.

After success, only newly created regular files and directories are copied back, up to 256 entries and 64 MiB. A copy failure can leave partial output. Check the folder before retrying. Jobs have one CPU’s worth of time, 512 MiB of memory and 48 tasks. The command timeout defaults to 30 seconds and allows 1–120 seconds. The service has five extra seconds for setup and cleanup. Each output stream retains up to 32 KiB. [Provider privacy](providers.md) controls whether the model can see the output. Local speech can include up to 500 characters of private results.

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
