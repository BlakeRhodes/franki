# Start a process or open existing work

In the conversation where you created a website, ask “Start up the server and open a browser for me.” For a local static page, franki can start a server on an available loopback port, check the page and send its address to the desktop. Specify a port if it matters. If another program owns that port, stop that program yourself or choose another port.

## System monitoring and discovery

With **Enable computer tools** on, franki takes one local inventory and resource sample as the host starts. The startup snapshot stays in memory until franki exits. If computer tools were off at startup, enable them for live readings. The next launch will supply a startup sample. There is no continuous polling.

Try these questions in Chat or Talk.

- “Investigate your current environment.” The inventory covers Linux, kernel, processor, visible graphics vendors, display configuration and detected developer tools. Version labels come from local installations. This check does not launch programs or change your [selected SDK](memory.md).
- “Which versions of Node.js are installed?” The active version is the one visible to the host. A version manager can have other installations, including tools outside the host’s search path. An unknown version means franki found the tool but couldn't read its release.
- “What AI agents do we have available?” The local catalog covers Codex, Claude Code, Gemini CLI, OpenCode, Aider, GitHub Copilot CLI and Goose. Its capabilities describe typical uses. Local installations are separate from connected MCP services. Delegation is disabled.
- “What has changed since you started?” franki checks the registered software again and reports additions, removals, changes and lost availability. An inaccessible location can make a comparison inconclusive.
- “How much memory and disk space are available now?” System, home and franki data locations can share a disk. Don't add their free space together.
- “How has CPU and RAM changed since startup?” Compare the two samples. CPU use is measured over about a quarter second. Host uptime measures time since Linux booted.
- “Which programs are using the most RAM?” franki groups up to five results by executable name for the host account. Resident memory can count shared pages more than once. CPU percentages use one logical CPU as 100%. The list gives no control over the programs.

For a closer check, ask “Verify the Git version”, “Is Codex installed and ready to use?” or “List local Ollama models.” The `computer.verify_installation` tool runs a fixed, noninteractive command under [computer permissions](security.md). Codex and Claude Code support sign-in checks. franki discards their output and uses only the exit status. A successful check says nothing about account limits or whether a particular task will succeed. Startup never runs these commands.

The security log records `startup_snapshot`. Look in **Debug log → Latest request** for `computer.discover_system`, `computer.discover_development_tools`, `computer.discover_agents`, `computer.system_status` or `computer.top_processes`. These checks omit command lines, environment variables, network addresses and file paths. Program names are sampled only on request. Answers follow the usual [sharing](providers.md) and [conversation retention](memory.md) settings.

## Open a file, folder or link

Try “Open it” after creating a document, or give an absolute file path, directory or HTTP or HTTPS URL. The window opens **on the Linux host**, even if you asked from a phone or Echo. A successful desktop handoff means that `xdg-open` accepted the request. The application may still fail to display the resource. Executable files and desktop launchers are excluded.

With sharing enabled, franki tracks up to 16 recent local files and directories per conversation in memory and checks their identity before reuse. Finding a file and verifying its contents are separate checks. Choose between ambiguous files by name or number. If a file has disappeared or changed, give its current path. A launch request does not authorize rebuilding the file.

## Inspect or stop a process

Ask “Inspect the server” or “Stop the server” in the original conversation. A managed process can continue when you close a tab, change conversations or finish a request. **Stop** in Chat cancels a request. To stop a running program, ask explicitly. Archiving or forgetting the conversation leaves the process running and grants no access to another conversation. Stop it before forgetting, or exit franki to stop all managed process groups.

franki manages up to eight processes. Each runs with your Linux account’s access in its own process group, with literal arguments and an explicit working directory. The host keeps the most recent 32 KiB of each output stream in memory. Startup has a ten-second default limit and a sixty-second maximum. Failed launches are cleaned up. On stop, the group gets five seconds to exit before forced termination.

## Check startup and retry

Look in **Debug log → Latest request**. A typical launch shows `computer.start_process`, HTTP readiness and `computer.open_resource`. A port check uses the process group’s actual listening sockets. HTTP readiness also requires a successful response or redirect from the local endpoint. The host does these checks internally.

If opening failed, restore the graphical session and say “Try again.” franki can reuse the running process. If startup failed, franki can use the same file again. Retry rechecks current permissions. [Security and approvals](security.md) and [provider privacy](providers.md) also apply to these operations.

## Understand a failed command

Ask “What failed here?” or “What went wrong?” in the same conversation. With memory, file and command sharing enabled, franki checks the preceding request locally. Asking for an explanation won't repeat the command or request approval. Older records may only show which step ran and where verification stopped.

New command records include the step, exit status, verification result and recognized program names. For failures, franki can identify common errors and count changes to tracked paths. A failed command can leave files behind. These counts cover only paths the host could track. The diagnostic record omits command arguments and raw output.

Each command starts in a fresh noninteractive shell. If a newly installed compiler is missing, check its path in that shell. A version manager such as SDKMAN may need initialization in each command. An absolute path to the installed tool can also work.
