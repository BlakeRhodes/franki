"""Narrow exceptions to shell confirmations for locally understood file operations."""

import re
import stat
from dataclasses import replace
from pathlib import Path

from tree_sitter import Parser

from franki.shell import BASH, SUBSTITUTION, literal_path, plan_command, word
from franki.verification import Budget, Limit, expand, info

# Match the current user request only. An ambiguous instruction can still go
# through the ordinary one-shot confirmation.
PREFIX = re.compile(
    r"^(?:work in (?P<folder>[^\n]+?)(?: on my computer)?[.,]\s+)?"
    r"(?:franki[, ]+)?(?:(?:can|could|would) you )?(?:please )?",
    re.IGNORECASE,
)
EDIT = r"(?i:edit|change|update|replace|correct|fix|set)\b"
MOVE = re.compile(r"(?:move|rename)\b", re.IGNORECASE)


def path_names(path, folder):
    names = {str(path)}
    for base, prefix in ((folder, ""), (Path.home(), "~/")):
        if path.is_relative_to(base):
            names.add(prefix + str(path.relative_to(base)))
    return names


def requested_rename(request, source, dest, folder):
    # A free destination alone is insufficient if the model dropped part
    # of a filename. Compare both operands with the direct instruction.
    def operand(path):
        names = "|".join(re.escape(n) for n in path_names(path, folder))
        return rf"""[`'"]?(?:{names})[`'"]?"""

    return re.match(
        r"(?i:rename|move) (?i:(?:the )?(?:file )?)"
        + operand(source)
        + r" (?i:to|as) "
        + operand(dest)
        + r"(?=$|[.,!?](?:\s|$)| (?i:in |only if |if |please))",
        request,
    )


def requested_edit(request, path, folder):
    if re.search(
        r"\b(?:never|don['’]t|do not|instead of|avoid|unless|whether|except|not)\b",
        request,
        re.IGNORECASE,
    ):
        return False
    for name in path_names(path, folder):
        target = r"""[`'"]?""" + re.escape(name) + r"""[`'"]?(?=$|[\s,:]|\.(?:\s|$))"""
        if re.match(r"(?i:in) " + target + r"[, ]+" + EDIT, request):
            return True
        if re.match(
            EDIT + r" (?:[\w ,='\"]{1,120} (?i:in|of) )?(?i:(?:the )?(?:file )?)" + target, request
        ):
            return True
    return False


def literal(node):
    if node.type == "concatenation":
        return all(
            part.type in {"word", "string", "raw_string"} and literal(part)
            for part in node.children
        )
    if node.type == "raw_string":
        return True
    if node.type not in {"word", "string"}:
        return False
    text = node.text.decode()
    if node.type == "word":
        text = text.replace("\\ ", " ")
    if node.type == "word" and re.search(r"[*?\[{}~]", text.removeprefix("~/")):
        return False
    return not re.search(r"[$`\\!]", text)


def arguments_for(program, args, folder):
    values = []
    for i, arg in enumerate(args):
        if literal(arg):
            value = word(arg)
            if arg.text.startswith(b"~/"):
                value = str(Path.home() / value[2:])
            if not value:
                return
            values.append(value)
        elif (
            program == "cp"
            and i == len(args) - 2
            and arg.type == "word"
            and re.fullmatch(r"(?:~/)?(?:[\w.-]+/)*\*\.[\w-]+", arg.text.decode())
        ):
            # Expand a single directory locally. No glob or matched filename
            # is ever interpreted by a shell. Recheck the list before launch.
            matches = sorted(expand(arg, folder, Budget()))
            if not matches:
                return
            values.extend(map(str, matches))
        else:
            return
    return values


def routine_argv(plan, request):
    """Only run fixed executables with literal arguments, never a relaxed shell string."""
    root = Parser(BASH).parse(plan.command.encode()).root_node
    if root.has_error or root.child_count != 1:
        return
    node = root.children[0]
    redirect = None
    if node.type == "redirected_statement" and node.child_count == 2:
        node, redirect = node.children
    if node.type != "command":
        return
    name = node.child_by_field_name("name")
    args = node.children_by_field_name("argument")
    if not name or node.children != [name, *args]:
        return
    program = name.text.decode()
    values = arguments_for(program, args, plan.folder)
    if not values:
        return
    folder = plan.folder
    prefix = PREFIX.match(request)
    scope = Path(prefix["folder"]).expanduser() if prefix["folder"] else None
    request = request[prefix.end() :]
    targets = set(plan.state["targets"])
    if redirect:
        return extract_argv(program, values, redirect, targets, folder)
    if program == "sed":
        return edit_argv(values, targets, folder, scope, request)
    if program in {"mv", "cp", "mkdir"}:
        return transfer_argv(program, values, targets, folder, scope, request)


def extract_argv(program, values, redirect, targets, folder):
    if (
        program != "unzip"
        or len(values) != 3
        or values[0] != "-p"
        or redirect.type != "file_redirect"
        or redirect.child_count != 2
        or redirect.children[0].type != ">"
        or not literal(redirect.children[1])
        or any(s.startswith("-") for s in values[1:])
    ):
        return
    dest = literal_path(redirect.children[1], folder)
    if dest and targets == {str(dest)} and info(dest) is None:
        return (
            "/bin/bash",
            "-C",
            "-c",
            '/usr/bin/unzip -p "$1" "$2" > "$3"',
            "unzip",
            *values[1:],
            str(dest),
        )


def edit_argv(values, targets, folder, scope, request):
    if (
        values[:1] != ["-i"]
        or len(values) not in (3, 4)
        or values[2:-1] not in ([], ["--"])
        or not SUBSTITUTION.fullmatch(values[1])
    ):
        return
    path = folder / values[-1]
    if (
        ".." in path.parts
        or targets != {str(path)}
        or (scope and not path.is_relative_to(scope))
        or not requested_edit(request, path, scope or folder)
    ):
        return
    st = info(path)
    if st and stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
        return ("/usr/bin/sed", "-i", values[1], "--", str(path))


def transfer_argv(program, values, targets, folder, scope, request):
    if program == "mv" and not MOVE.match(request):
        return
    option = "-p" if program == "mkdir" else "-n"
    guarded = values[:1] in ([option], ["--no-clobber"] if option == "-n" else ["--parents"])
    if guarded:
        values.pop(0)
    if values[:1] == ["--"]:
        values.pop(0)
    elif any(v.startswith("-") for v in values):
        return
    paths = [folder / v for v in values]
    if not paths or len(paths) > 64 or any(".." in p.parts for p in paths):
        return
    if program == "mkdir":
        if not targets.issubset(map(str, paths)):
            return
        return ("/usr/bin/mkdir", *(["-p"] if guarded else []), "--", *values)
    if len(paths) < 2:
        return
    if program == "mv" and scope and not all(path.is_relative_to(scope) for path in paths):
        return
    *sources, dest = paths
    for source in sources:
        st = info(source)
        # A missing input to a standalone no-clobber copy is a normal
        # command error. Let the model see it and correct its path.
        if not st and program == "cp" and guarded and len(sources) == 1:
            continue
        if not st or not stat.S_ISREG(st.st_mode):
            return
    st = info(dest)
    into = st and stat.S_ISDIR(st.st_mode)
    if not into and (len(sources) > 1 or values[-1].endswith("/")):
        return
    if (
        program == "mv"
        and not into
        and not requested_rename(request, sources[0], dest, scope or folder)
    ):
        return
    outputs = [dest / source.name if into else dest for source in sources]
    if not targets.issubset(map(str, paths + outputs)) or len(set(outputs)) != len(outputs):
        return
    if not guarded and any(info(target) for target in outputs):
        return
    # Keep no-clobber active even if a file appears after the final check.
    return (f"/usr/bin/{program}", "-n", *([] if into else ["-T"]), "--", *values)


def computer_plan(arguments, request, strict=False):
    plan = plan_command(**arguments)
    if (
        strict
        or not request
        or (not plan.destructive and not plan.command.lstrip().startswith(("cp ", "unzip ")))
    ):
        return plan
    try:
        argv = routine_argv(plan, request.strip())
    except (Limit, OSError, RuntimeError, ValueError):
        return plan
    return replace(plan, destructive=False, argv=argv) if argv else plan
