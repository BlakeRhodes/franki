"""Read-only utilities available in process on every live turn."""

import ast
import math
import operator
import re
import statistics as stats
from datetime import UTC, datetime, timedelta
from decimal import Decimal, DecimalException, localcontext
from functools import cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server import Server
from mcp.types import Tool
from pint import UnitRegistry
from pint.errors import PintError

OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Pow: operator.pow,
}
FUNCTIONS = {"sqrt": Decimal.sqrt, "abs": abs, "floor": math.floor, "ceil": math.ceil}


def number(value):
    value = Decimal(str(value))
    if not value.is_finite() or abs(value.adjusted()) > 100:
        raise ValueError("Use finite numbers with exponents between -100 and 100.")
    return value


def display(value):
    value = number(value)
    return format(value.normalize(), "f") if value else "0"


def calculate(expression):
    """Parse only numeric syntax. No evaluation, imports, attributes or user-defined calls."""
    if not 1 <= len(expression) <= 512 or not re.fullmatch(r"[0-9a-zA-Z.+*/^%() \-]+", expression):
        raise ValueError("Use one short arithmetic expression.")
    text = expression.strip().replace("^", "**")
    text = re.sub(r"(?<![.\w])((?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*%", r"(\1/100)", text)
    try:
        root = ast.parse(text, mode="eval")
    except (SyntaxError, RecursionError):
        raise ValueError("Invalid arithmetic expression.") from None
    if sum(1 for _ in ast.walk(root)) > 128:
        raise ValueError("Use a shorter expression.")

    def visit(node):
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return number(text[node.col_offset : node.end_col_offset])
        if isinstance(node, ast.Name) and node.id == "pi":
            return Decimal("3.141592653589793238462643383279503")
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            value = visit(node.operand)
            return -value if isinstance(node.op, ast.USub) else value
        if isinstance(node, ast.BinOp) and type(node.op) in OPERATORS:
            left, right = visit(node.left), visit(node.right)
            if isinstance(node.op, ast.Pow) and (abs(right) > 100 or right != int(right)):
                raise ValueError("Use an integer power from -100 to 100.")
            return number(OPERATORS[type(node.op)](left, right))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in FUNCTIONS
            and len(node.args) == 1
            and not node.keywords
        ):
            return number(FUNCTIONS[node.func.id](visit(node.args[0])))
        raise ValueError("Only arithmetic, pi, sqrt, abs, floor and ceil are supported.")

    return {"value": display(visit(root.body))}


@cache
def registry():
    return UnitRegistry(non_int_type=Decimal)


def unit(text):
    aliases = {
        "celsius": "degC",
        "fahrenheit": "degF",
        "°C": "degC",
        "°F": "degF",
        "degrees celsius": "degC",
        "degrees fahrenheit": "degF",
        "°K": "kelvin",
    }
    text = text.strip()
    text = aliases.get(text, aliases.get(text.lower(), text))
    if text in {"C", "F"}:
        raise ValueError("For temperatures use degC or degF.")
    text = re.sub(r"\s+per\s+", "/", text)
    text = re.sub(
        r"^(square|cubic) ([a-zA-Z]+)$",
        lambda m: m[2] + ("**2" if m[1] == "square" else "**3"),
        text,
    )
    text = text.replace("²", "**2").replace("³", "**3").replace("^", "**")
    text = re.sub(r"(?<=[A-Za-z])([23])\b", r"**\1", text)
    part = r"[A-Za-zµ_]+(?:\*\*[23])?"
    if not re.fullmatch(rf"{part}(?:\s*/\s*{part})?", text):
        raise ValueError("Use a unit name, symbol, square, cube or ratio such as kg/m^3.")
    return registry().Unit(text)


def convert_units(value, from_unit, to_unit):
    source, target = unit(from_unit), unit(to_unit)
    converted = registry().Quantity(number(value), source).to(target)
    return {"value": display(converted.magnitude), "unit": str(target)}


def statistics(values):
    numbers = [number(v) for v in values]
    return {
        "count": len(numbers),
        "sum": display(sum(numbers)),
        "min": display(min(numbers)),
        "max": display(max(numbers)),
        "mean": display(stats.mean(numbers)),
        "median": display(stats.median(numbers)),
        "population_stdev": display(stats.pstdev(numbers)),
        "sample_stdev": display(stats.stdev(numbers)) if len(numbers) > 1 else None,
    }


def count_compare(text, substring=None, other=None):
    result = {"characters": len(text), "words": len(text.split()), "lines": len(text.splitlines())}
    if substring is not None:
        result["occurrences"] = text.count(substring)
    if other is not None:
        result["equal"] = text == other
    return result


@cache
def local_zone():
    with open("/etc/localtime", "rb") as source:
        return ZoneInfo.from_file(source, key="local")


def zone(name):
    if name == "local":
        return local_zone()
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Use an IANA time zone like America/Chicago or UTC.") from None


def wall_time(value, tz):
    if value.tzinfo is not None:
        return value.astimezone(tz)
    first = value.replace(tzinfo=tz)
    if first.astimezone(UTC).astimezone(tz).replace(tzinfo=None) != value:
        raise ValueError("This local time does not exist because of a clock change.")
    if first.utcoffset() != first.replace(fold=1).utcoffset():
        raise ValueError("Ambiguous local time. Supply an explicit UTC offset.")
    return first


def date_time(start=None, timezone="local", to_timezone=None, days=0, end=None):
    source = zone(timezone)
    instant = wall_time(datetime.fromisoformat(start), source) if start else datetime.now(source)
    if days and end:
        raise ValueError("Supply either days to add or an end date.")
    if days:
        instant = wall_time(instant.replace(tzinfo=None) + timedelta(days=days), source)
    target = zone(to_timezone) if to_timezone else source
    when = instant.astimezone(target)
    result = {
        "datetime": when.isoformat(timespec="seconds"),
        "weekday": when.strftime("%A"),
        "timezone": target.key,
        "abbreviation": when.tzname(),
    }
    if end:
        until = wall_time(datetime.fromisoformat(end), source)
        result["calendar_days"] = (until.date() - instant.date()).days
        result["elapsed_seconds"] = (
            until.astimezone(UTC) - instant.astimezone(UTC)
        ).total_seconds()
    return result


def string(size):
    return {"type": "string", "minLength": 1, "maxLength": size}


def tool(function, description, properties, required=()):
    return Tool(
        name=function.__name__,
        description=description,
        inputSchema={
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
    )


TOOLS = [
    tool(
        calculate,
        "Compute arithmetic with + - * / ** (integer powers), pi, sqrt, abs, floor, ceil. Write percentages as /100. Use floor for whole items.",
        {"expression": string(512)},
        ["expression"],
    ),
    tool(
        convert_units,
        "Convert a measurement, including mass, length, volume, speed, duration or temperature. Use units like lb, g, inch^3, cm^3, degC, degF.",
        {"value": {"type": "number"}, "from_unit": string(64), "to_unit": string(64)},
        ["value", "from_unit", "to_unit"],
    ),
    tool(
        date_time,
        "Current host time with no arguments. Use ISO start and optional end for elapsed seconds and calendar days, or add signed days. Use IANA timezone and to_timezone.",
        {
            "start": string(48),
            "end": string(48),
            "days": {"type": "integer", "minimum": -365000, "maximum": 365000},
            "timezone": string(64),
            "to_timezone": string(64),
        },
    ),
    tool(
        statistics,
        "Compute count, sum, minimum, maximum, mean, median and population and sample standard deviations.",
        {"values": {"type": "array", "items": {"type": "number"}, "minItems": 1, "maxItems": 500}},
        ["values"],
    ),
    tool(
        count_compare,
        "Count characters, whitespace-separated words, lines, non-overlapping substring occurrences and exact equality to other. Case sensitive.",
        {
            "text": {"type": "string", "maxLength": 16000},
            "substring": string(512),
            "other": {"type": "string", "maxLength": 16000},
        },
        ["text"],
    ),
]
FUNCTIONS_BY_NAME = {
    fn.__name__: fn for fn in (calculate, convert_units, date_time, statistics, count_compare)
}


def create_server():
    server = Server("franki utilities")

    @server.list_tools()
    async def list_tools():
        return TOOLS

    @server.call_tool()
    async def call_tool(name, arguments):
        if name not in FUNCTIONS_BY_NAME:
            raise ValueError("Unknown utility.")
        try:
            with localcontext() as ctx:
                ctx.prec = 34
                return FUNCTIONS_BY_NAME[name](**arguments)
        except (DecimalException, OverflowError, ZeroDivisionError):
            raise ValueError("Invalid calculation or out-of-range value.") from None
        except PintError:
            raise ValueError(
                "Unknown or incompatible units. Check the dimensions and symbols."
            ) from None

    return server
