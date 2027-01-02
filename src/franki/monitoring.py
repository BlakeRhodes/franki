"""Read-only Linux host samples. No shell, subprocess arguments or network probes."""

import asyncio
import os
import platform
import re
import shutil
import time
from contextlib import suppress
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path

from franki import discovery

INVENTORIES = {"discover_system", "discover_development_tools", "discover_agents"}
TOOLS = frozenset(INVENTORIES | {"system_status", "top_processes"})
PROC = Path("/proc")
SYS = Path("/sys")
GIB = 1024**3
INTERVAL = 0.25
METRICS = ("cpu", "load", "ram", "swap", "disk", "uptime", "network")
UNAVAILABLE = (OSError, ValueError, IndexError, KeyError, RuntimeError)


def read(path):
    with path.open(errors="replace") as stream:
        return stream.read(16384)


def timestamp():
    return datetime.now(UTC).isoformat(timespec="seconds")


def inventory():
    facts = {
        "sampled_at": timestamp(),
        "os": "Linux",
        "kernel": os.uname().release,
        "architecture": os.uname().machine,
        "logical_cpus": os.cpu_count(),
        "display_configured": bool(os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")),
    }
    with suppress(*UNAVAILABLE):
        facts["os"] = platform.freedesktop_os_release()["PRETTY_NAME"][:100]
    with suppress(*UNAVAILABLE):
        if cpu := re.search(r"^model name\s*:\s*(.+)", read(PROC / "cpuinfo"), re.MULTILINE):
            facts["cpu"] = cpu[1][:120]
    with suppress(*UNAVAILABLE):
        if total := re.search(r"^MemTotal:\s+(\d+) kB", read(PROC / "meminfo"), re.MULTILINE):
            facts["ram_total_gib"] = round(int(total[1]) / 1024**2, 1)
    vendors = {"0x10de": "NVIDIA", "0x1002": "AMD", "0x8086": "Intel"}
    graphics = []
    with suppress(*UNAVAILABLE):
        for card in islice((SYS / "class/drm").glob("card[0-9]*"), 128):
            if re.fullmatch(r"card\d+", card.name):
                with suppress(*UNAVAILABLE):
                    vendor = read(card / "device/vendor").strip()
                    graphics.append(vendors.get(vendor, "unknown"))
    if graphics:
        facts["graphics_vendors"] = graphics
    facts["software"] = discovery.software()
    return facts


def cpu_ticks():
    fields = read(PROC / "stat").splitlines()[0].split()
    if fields[0] != "cpu" or len(fields) < 5:
        raise ValueError
    ticks = list(map(int, fields[1:9]))  # guest time is already counted in user/nice
    return sum(ticks), sum(ticks[3:5])


def status(directory):
    facts = {"sampled_at": timestamp()}
    with suppress(*UNAVAILABLE):
        total, idle = cpu_ticks()
        time.sleep(INTERVAL)
        end, free = cpu_ticks()
        if end > total and 0 <= free - idle <= end - total:
            facts["cpu_busy_percent"] = round(100 * (1 - (free - idle) / (end - total)), 1)
    with suppress(*UNAVAILABLE):
        facts["load_1_5_15_min"] = [round(n, 2) for n in os.getloadavg()]
    with suppress(*UNAVAILABLE):
        facts["uptime_seconds"] = int(float(read(PROC / "uptime").split()[0]))
    with suppress(*UNAVAILABLE):
        values = dict(re.findall(r"^(\w+):\s+(\d+) kB", read(PROC / "meminfo"), re.MULTILINE))
        for label, field in (
            ("ram_total", "MemTotal"),
            ("ram_available", "MemAvailable"),
            ("swap_total", "SwapTotal"),
            ("swap_free", "SwapFree"),
        ):
            if field in values:
                facts[label + "_gib"] = round(int(values[field]) / 1024**2, 2)
    disks = {}
    for label, path in (("system", Path("/")), ("home", Path.home()), ("franki", directory)):
        with suppress(*UNAVAILABLE):
            usage = shutil.disk_usage(path)
            disks[label] = {
                "free_gib": round(usage.free / GIB, 2),
                "total_gib": round(usage.total / GIB, 2),
            }
    facts["disks"] = disks
    with suppress(*UNAVAILABLE):
        facts["interfaces_up"] = sum(
            read(n / "operstate").strip() == "up"
            for n in islice((SYS / "class/net").iterdir(), 256)
            if n.name != "lo"
        )
    return facts


def processes():
    """Keys identify a process lifetime, even when the kernel reuses a PID."""
    rows = {}
    uid = os.getuid()
    for entry in islice(PROC.glob("[0-9]*"), 8192):
        with suppress(*UNAVAILABLE):
            if entry.stat().st_uid != uid:
                continue
            # comm (field 2) can itself contain spaces and parentheses.
            fields = read(entry / "stat").rsplit(")", 1)[1].split()
            name = Path(os.readlink(entry / "exe")).name
            if not re.fullmatch(r"[a-zA-Z0-9_.+-]{1,64}", name):
                name = "other"
            rows[entry.name, int(fields[19])] = (
                name,
                int(fields[11]) + int(fields[12]),
                int(fields[21]),
            )
    return rows


def busiest(by):
    first = processes()
    if by == "cpu":
        start = time.monotonic()
        time.sleep(INTERVAL)
        latest = processes()
        ticks = (time.monotonic() - start) * os.sysconf("SC_CLK_TCK")
    else:
        latest = first
    totals = {}
    for key in first.keys() & latest.keys():
        name, cpu, pages = latest[key]
        if by == "cpu":
            amount = 100 * (cpu - first[key][1]) / ticks
        else:
            amount = pages * os.sysconf("SC_PAGE_SIZE") / 1024**2
        if amount > 0:
            totals[name] = totals.get(name, 0) + amount
    unit = "% of one CPU" if by == "cpu" else "MiB RSS"
    top = sorted(totals.items(), key=lambda x: (-x[1], x[0]))[:5]
    summary = ", ".join(f"{name} {amount:.1f} {unit}" for name, amount in top)
    label = "CPU use" if by == "cpu" else "resident memory"
    return {
        "sampled_at": timestamp(),
        "by": by,
        "unit": unit,
        "programs": {name: round(n, 1) for name, n in top},
        "summary": f"Top programs for this account by {label} include {summary}."
        if summary
        else "No measurable program activity was visible for this account.",
    }


def describe(data, metrics=None):
    if "kernel" in data:
        parts = [
            f"{data['os']} on {data['architecture']}",
            f"{data.get('cpu', 'CPU')} with {data['logical_cpus'] or 'unknown'} logical CPUs",
        ]
        if total := data.get("ram_total_gib"):
            parts[-1] += f" and {total} GiB of RAM"
        if graphics := data.get("graphics_vendors"):
            parts.append("Graphics vendors include " + ", ".join(graphics))
        parts.append(discovery.summary(data["software"], overview=True))
    elif "software" in data:
        parts = [discovery.summary(data["software"])]
    else:
        readings = {}
        if "cpu_busy_percent" in data:
            readings["cpu"] = f"CPU {data['cpu_busy_percent']}% busy"
        if load := data.get("load_1_5_15_min"):
            readings["load"] = "Load averages over 1, 5 and 15 minutes are " + ", ".join(
                map(str, load)
            )
        for key, label, field in (("ram", "RAM", "available"), ("swap", "Swap", "free")):
            amount = data.get(f"{key}_{field}_gib")
            total = data.get(f"{key}_total_gib")
            if amount is not None and total is not None:
                readings[key] = f"{label} {amount} of {total} GiB {field}"
        if data["disks"]:
            readings["disk"] = ". ".join(
                f"{label.capitalize()} disk {disk['free_gib']} of {disk['total_gib']} GiB free"
                for label, disk in data["disks"].items()
            )
        if "uptime_seconds" in data:
            hours, minutes = divmod(data["uptime_seconds"] // 60, 60)
            readings["uptime"] = f"Host uptime {hours} hours {minutes} minutes"
        if "interfaces_up" in data:
            readings["network"] = f"Network interfaces up {data['interfaces_up']}"
        parts = [readings.get(m, f"{m.upper()} reading unavailable") for m in (metrics or METRICS)]
    return ". ".join(parts or ["System readings unavailable"]) + "."


class Monitor:
    def __init__(self, directory):
        self.directory = directory
        self.baseline = {}

    async def sample(self, tool, by="cpu"):
        try:
            async with asyncio.timeout(3):
                if tool == "discover_system":
                    return await asyncio.to_thread(inventory)
                if tool == "system_status":
                    return await asyncio.to_thread(status, self.directory)
                if tool == "top_processes":
                    return await asyncio.to_thread(busiest, by)
                raise ValueError("Unknown host reading.")
        except UNAVAILABLE as error:
            raise ValueError("The host reading is unavailable.") from error

    async def startup(self, settings):
        if not settings.computer_enabled:
            return
        if not settings.audit.record(
            "computer", "startup_snapshot", decision="allow", status="started"
        ):
            return
        tools = ("discover_system", "system_status")
        readings = await asyncio.gather(*(self.sample(t) for t in tools), return_exceptions=True)
        self.baseline = {t: r for t, r in zip(tools, readings) if isinstance(r, dict)}
        outcome = "completed" if len(self.baseline) == 2 else "incomplete"
        settings.audit.record("computer", "startup_snapshot", decision="allow", status=outcome)
        print(f"Host discovery at startup {outcome}.", flush=True)

    async def inventory_report(self, tool, when, tool_id):
        keys = [
            key
            for key in discovery.CATEGORY
            if (
                tool == "discover_system"
                or (key in discovery.AGENTS) == (tool == "discover_agents")
            )
            and (not tool_id or key == tool_id)
        ]
        if not keys:
            raise ValueError("Unknown inventory item.")
        result = {}
        lines = []
        if when != "now":
            if baseline := self.baseline.get("discover_system"):
                if tool == "discover_system":
                    result["startup"] = baseline
                else:
                    records = discovery.Inventory()
                    for key in keys:
                        records[key] = baseline["software"][key]
                        records.identities[key] = baseline["software"].identities[key]
                    result["startup"] = {"sampled_at": baseline["sampled_at"], "software": records}
                lines.append("At Franki startup — " + describe(result["startup"]))
            else:
                lines.append("No Franki startup sample is available.")
        if when != "startup":
            if tool == "discover_system":
                result["now"] = await self.sample(tool)
            else:
                async with asyncio.timeout(3):
                    result["now"] = {
                        "sampled_at": timestamp(),
                        "software": await asyncio.to_thread(discovery.software, keys),
                    }
            lines.append(describe(result["now"]))
        if when == "compare" and "startup" in result:
            now = result["now"]["software"]
            result["changes"] = discovery.changes(result["startup"]["software"], now)
            lines = [
                kind.capitalize() + " — " + ", ".join(now[k]["name"] for k in group) + "."
                for kind, group in result["changes"].items()
            ]
            if not lines:
                lines.append("I detected no software changes since startup.")
        return {**result, "summary": " ".join(lines)}

    async def report(self, tool, when="now", by="cpu", metrics=None, tool_id=None):
        if tool in INVENTORIES:
            return await self.inventory_report(tool, when, tool_id)
        if tool == "top_processes":
            return await self.sample(tool, by)
        result = {}
        lines = []
        if when in {"startup", "compare"}:
            if data := self.baseline.get(tool):
                result["startup"] = data
                lines.append("At Franki startup — " + describe(data, metrics))
            else:
                lines.append("No Franki startup sample is available.")
        if when in {"now", "compare"}:
            result["now"] = await self.sample(tool)
            lines.append(("Now — " if when == "compare" else "") + describe(result["now"], metrics))
        return {**result, "summary": " ".join(lines)}


def requested(tool, text):
    """Only expose host tools on relevant turns, especially the list of running programs."""
    if tool == "discover_agents":
        return bool(
            re.search(
                r"\b(?:agents?|coding assistants?|" + "|".join(discovery.AGENTS) + r")\b",
                text,
                re.IGNORECASE,
            )
        )
    if tool == "discover_development_tools":
        return bool(
            re.search(
                r"\b(?:development|developer|environments?|sdks?|jdks?|rust|tools?|toolchains?|installed|versions?|"
                + "|".join(discovery.CATEGORY)
                + r")\b",
                text,
                re.IGNORECASE,
            )
        )
    if tool == "top_processes":
        return bool(
            re.search(
                r"\b(?:apps?|applications?|programs?|process(?:es)?|busiest)\b|"
                r"\b(?:using|taking up|consuming|hogging) (?:the )?(?:most |my |all )?(?:ram|memory|cpu)\b",
                text,
                re.IGNORECASE,
            )
        )
    return bool(
        re.search(
            r"\b(?:host|computer|system|machine|hardware|linux|operating system|os|kernel|cpu|processor|"
            r"gpu|graphics|environment|resources|load|uptime|ram|memory|swap|disk|storage|drive|network|"
            r"performance|slow|startup|specs|inventory|toolchains?|installed|laptop|desktop)\b"
            r"|\b(?:when|since) you started\b",
            text,
            re.IGNORECASE,
        )
    )


def capacity_question(text):
    """Supply live counters before reasoning about a resource budget from chat history."""
    return (
        re.search(
            r"\b(?:ram|disk|storage|swap|free memory|available memory)\b", text, re.IGNORECASE
        )
        and re.search(
            r"\b(?:do (?:i|we|you) have|is there|does (?:this|my|the) (?:host|computer|system) have)\b",
            text,
            re.IGNORECASE,
        )
        and re.search(r"\b(?:enough|available|free|at least|left)\b", text, re.IGNORECASE)
        and not re.search(
            r"\b(?:without|never|don.t|do not|hypothetical|startup|yesterday|remote)\b",
            text,
            re.IGNORECASE,
        )
    )


def direct_request(text):
    """Handle simple spoken checks locally. Leave compound tasks to the agent."""
    phrase = " ".join(re.findall(r"[\w']+", text.casefold()))
    phrase = re.sub(r"^(?:(?:hey )?frankie? |please |(?:can|could|would) you )+", "", phrase)
    if re.fullmatch(
        r"(?:what(?:'s| is)|which (?:apps?|programs?|process(?:es)?) (?:are|is)|what (?:apps|programs|processes) are) "
        r"(?:using|consuming|taking up) (?:the )?most (?:cpu|memory|ram)(?: right now| now)?",
        phrase,
    ) or re.fullmatch(r"(?:show |list )?(?:the )?top processes(?: by (?:cpu|memory|ram))?", phrase):
        return "top_processes", {
            "by": "memory" if re.search(r"\b(?:memory|ram)\b", phrase) else "cpu"
        }
    when = "now"
    if re.search(r"\bsince (?:you started|startup|you started up)$", phrase):
        when = "compare"
    elif re.search(r"\b(?:at startup|when you started(?: up)?)$", phrase):
        when = "startup"
    phrase = re.sub(
        r" (?:since |at |when )(?:startup|you started(?: up)?)$| (?:right )?now$", "", phrase
    )
    if when == "compare" and phrase in {"what has changed", "what's changed", "what changed"}:
        return "discover_system", {"when": when}
    if re.fullmatch(
        r"(?:hey )?tell me about (?:this|the) computer(?: that)? (?:we're|we are) on"
        r"(?: what do we have set up(?: what does it do(?: etc)?)?)?",
        phrase,
    ):
        return "discover_system", {"when": when}
    if re.fullmatch(
        r"(?:(?:what|which) |(?:list|show)(?: me)? (?:the )?)(?:local )?(?:ai |coding |ai coding )?agents"
        r"(?: do (?:we|i|you) have| are)?(?: installed| available)?",
        phrase,
    ):
        return "discover_agents", {"when": when}
    if re.fullmatch(
        r"(?:(?:what|which) |(?:list|show)(?: me)? (?:the )?)(?:development environments|development tools|developer tools|toolchains)"
        r"(?: do (?:we|i|you) have| are)?(?: installed| available)?",
        phrase,
    ):
        return "discover_development_tools", {"when": when}
    if when == "now":
        if agent := re.fullmatch(
            r"is (codex|claude(?: code)?) (?:installed and )?(?:ready(?: to use)?|authenticated|logged in|signed in)",
            phrase,
        ):
            return "verify_installation", {
                "tool_id": agent[1].split()[0],
                "check": "authentication",
            }
        if re.fullmatch(
            r"(?:(?:list|show)(?: me)? (?:the )?|(?:what|which) )(?:installed |local )?ollama models(?: are installed| do (?:we|i|you) have)?",
            phrase,
        ):
            return "verify_installation", {"tool_id": "ollama", "check": "models"}
    item = re.fullmatch(
        r"(?:what|which) versions? of (.+?) (?:are|is) installed|"
        r"(?:what|which) (.+?) versions? (?:are installed|do we have)|"
        r"is (.+?) (?:available|installed)",
        phrase,
    )
    if item and (key := discovery.ALIASES.get(item[item.lastindex])):
        tool = "discover_agents" if key in discovery.AGENTS else "discover_development_tools"
        return tool, {"when": when, "tool_id": key}
    if when == "now" and (
        probe := re.fullmatch(
            r"(?:verify|check) (?:the )?(?:version of (.+)|(.+?) version)", phrase
        )
    ):
        key = discovery.ALIASES.get(probe[1] or probe[2])
        if key and discovery.COMMANDS.get(key, (key,)):
            return "verify_installation", {"tool_id": key, "check": "version"}
    if when != "now" and re.fullmatch(r"what did you (?:detect|find|discover)", phrase):
        return "discover_system", {"when": when}
    phrase = re.sub(
        r"^(?:investigate|discover|scan|inspect|check|monitor|show(?: me)?|tell me about|"
        r"what(?:'s| is| was)|how (?:has|have|much)|compare) ",
        "",
        phrase,
    )
    phrase = re.sub(r"^(?:(?:this|the|my|our|your|current|local) )+", "", phrase)
    if re.fullmatch(
        r"(?:system |computer |machine |host )?(?:environment|hardware|specs)|system|computer|machine|host"
        r"|(?:system |computer |machine |host )(?:inventory|information|info|configuration)"
        r"|what (?:environment|system|computer|machine) are you running (?:in|on)"
        r"|what (?:system|computer|machine|hardware|operating system) (?:are you running on|are you on|do i have|are you running)",
        phrase,
    ):
        return "discover_system", {"when": when}
    if re.fullmatch(
        r"(?:system |computer |machine |host )(?:status|health|resources|load|performance|usage|uptime)|uptime"
        r"|how long has (?:the |this |my )?(?:computer|system|host) been (?:up|running)"
        r"|(?:cpu|ram|swap|disk|disk space|drive space|storage|network status|memory usage|memory and disk space|"
        r"cpu and (?:memory|ram)|(?:available|free) memory|memory (?:is|do i have))"
        r"(?: (?:usage|load|utilization|space|changed|is|are|do i have|left|available|free|in use))*",
        phrase,
    ):
        args = {"when": when}
        if "how long" in phrase:
            args["metrics"] = ["uptime"]
        elif metrics := re.findall(
            r"\b(?:cpu|ram|memory|swap|load|disk|drive|storage|uptime|network)\b", phrase
        ):
            aliases = {"memory": "ram", "drive": "disk", "storage": "disk"}
            args["metrics"] = list(dict.fromkeys(aliases.get(m, m) for m in metrics))
        return "system_status", args
