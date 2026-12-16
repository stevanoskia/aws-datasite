"""The load test's two checkpoints in the pipeline (.github/workflows/loadtest.yml).

    python3 scripts/loadtest_result.py parameters <file>   inputs from the environment -> SSM parameters as JSON in <file>;
                                                            prints the seconds the run takes, warm-up included
    python3 scripts/loadtest_result.py show <file>          the server's output -> a table of the figures (Markdown)

The log of a public repository is public: "show" prints the figures only if the server's answer has exactly the expected
form (numbers, known names, a commit). Anything else is refused without being shown.
"""

import json
import math
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAX_SECONDS = 50 * 60  # the pipeline's AWS session lasts an hour (terraform/modules/observability, loadtest_max_minutes)
MAX_RATE = 50

# The same patterns as the SSM document (terraform/modules/observability/main.tf); a test compares them
PATTERNS = {
    "Rate": r"^([0-9]{1,2}([.][0-9]{1,2})?)?$",
    "Peak": r"^([1-9][0-9]?)?$",
    "Duration": r"^[1-9][0-9]{0,3}[sm]$",
    "Warmup": r"^[0-9]{1,4}[sm]$",
    "Seed": r"^[0-9]{1,9}$",
}
INPUTS = {
    "Profile": "PROFILE", "Endpoint": "ENDPOINT", "Rate": "RATE", "Peak": "PEAK",
    "Duration": "DURATION", "Warmup": "WARMUP", "Seed": "SEED",
}  # fmt: skip
ALL = "all"  # every endpoint of the profile's mix


class Refused(Exception):
    pass


def traffic() -> dict:
    return json.loads((ROOT / "loadgen/profiles.json").read_text(encoding="utf-8"))


def profiles() -> dict:
    return traffic()["profiles"]


def test_profiles() -> list[str]:
    return sorted(name for name in profiles() if name != "background")


def endpoint_choices() -> list[str]:
    return [ALL, *sorted(traffic()["endpoints"])]


def seconds(text: str) -> int:
    return int(text[:-1]) * (60 if text.endswith("m") else 1)


def parameters(env: dict[str, str]) -> tuple[dict[str, list[str]], int]:
    values = {name: env.get(variable, "").strip() for name, variable in INPUTS.items()}
    if values["Profile"] not in test_profiles():
        raise Refused(f"profile: one of {', '.join(test_profiles())}")
    if values["Endpoint"] not in endpoint_choices():
        raise Refused(f"endpoint: one of {', '.join(endpoint_choices())}")
    for name, pattern in PATTERNS.items():
        if not re.fullmatch(pattern, values[name]):
            raise Refused(f"{name.lower()}: not a valid value")
    if values["Rate"] and not 0 < float(values["Rate"]) <= MAX_RATE:
        raise Refused(f"rate: above 0 and at most {MAX_RATE} per second")
    if values["Peak"] and profiles()[values["Profile"]]["shape"] != "spike":
        raise Refused("peak: only for the spike profile")
    total = seconds(values["Warmup"]) + seconds(values["Duration"])
    if seconds(values["Duration"]) < 10 or total > MAX_SECONDS:
        raise Refused(f"duration: at least 10s, and with the warm-up at most {MAX_SECONDS // 60}m")
    # Empty values are left out: the document's default (the profile's own) applies
    return {name: [value] for name, value in values.items() if value}, total


# --- The server's answer -------------------------------------------------------------------

NAME = re.compile(r"^[a-z_]{1,40}$")
VERSION = re.compile(r"^[0-9a-f]{40}$")


def is_count(value) -> bool:
    return type(value) is int and value >= 0


def is_number(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def is_duration(value) -> bool:
    return value is None or is_number(value)


def check(result: dict) -> dict:
    """Refuses anything but the expected form: only then may it be printed."""
    endpoints = set(traffic()["endpoints"])
    fields = {
        "v": lambda v: v == 1 and type(v) is int,
        "profile": lambda v: v in test_profiles(),
        "endpoint": lambda v: v in endpoint_choices(),
        "seed": is_count,
        "rate": is_number,
        "duration_s": is_count,
        "requests": is_count,
        "rps": is_number,
        "failed": lambda v: is_number(v) and v <= 1,
        "dropped": is_count,
        "vus_max": is_count,
        "ms": lambda v: isinstance(v, list) and len(v) == 6 and all(map(is_duration, v)),
        "endpoints": lambda v: isinstance(v, list)
        and len(v) <= len(endpoints)
        and all(
            isinstance(e, list) and len(e) == 7 and e[0] in endpoints and is_count(e[1])
            and is_number(e[2]) and e[2] <= 1 and all(map(is_duration, e[3:]))
            for e in v
        ),  # fmt: skip
        "version": lambda v: isinstance(v, str) and bool(VERSION.fullmatch(v)),
        "warmup_s": is_count,
        "k6_exit": lambda v: type(v) is int and 0 <= v <= 255,
        "rows": lambda v: v is None
        or (isinstance(v, dict) and len(v) <= 30 and all(isinstance(k, str) and NAME.fullmatch(k) and is_count(n) for k, n in v.items())),
    }
    if not isinstance(result, dict) or set(result) != set(fields):
        raise Refused("unexpected fields")
    for name, valid in fields.items():
        if not valid(result[name]):
            raise Refused(f"field {name}")
    return result


def read(output: str) -> dict:
    lines = [line for line in output.splitlines() if line.startswith("RESULT ")]
    if len(lines) != 1:
        raise Refused("no single RESULT line")
    try:
        return check(json.loads(lines[0][len("RESULT ") :]))
    except ValueError as error:
        raise Refused("not JSON") from error


def ms(value) -> str:
    return "–" if value is None else f"{value:,.1f}"


def table(result: dict) -> str:
    total = result["ms"]
    only = "" if result["endpoint"] == ALL else f", only {result['endpoint']}"
    lines = [
        f"### Load test: {result['profile']}{only}, seed {result['seed']}, {result['rate']}/s for {result['duration_s']} s"
        f" (warm-up {result['warmup_s']} s), app {result['version'][:7]}",
        "",
        "| requests | per second | unexpected | dropped | most VUs | avg ms | median | p90 | p95 | p99 | max |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        f"| {result['requests']:,} | {result['rps']} | {result['failed'] * 100:.2f}% | {result['dropped']:,} | {result['vus_max']} | "
        + " | ".join(ms(v) for v in total)
        + " |",
        "",
        "| endpoint | requests | unexpected | median ms | p90 | p95 | p99 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name, count, failed, *durations in sorted(result["endpoints"], key=lambda e: -e[1]):
        lines.append(f"| {name} | {count:,} | {failed * 100:.2f}% | " + " | ".join(ms(v) for v in durations) + " |")
    if result["rows"]:
        lines += ["", "Rows at the start (PostgreSQL's estimates): " + ", ".join(f"{k} {v:,}" for k, v in sorted(result["rows"].items()))]
    if result["k6_exit"]:
        lines += ["", f"k6 ended with exit code {result['k6_exit']}."]
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] not in ("parameters", "show"):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        if argv[1] == "parameters":
            values, total = parameters(dict(os.environ))
            Path(argv[2]).write_text(json.dumps(values), encoding="utf-8")
            print(total)
        else:
            result = read(Path(argv[2]).read_text(encoding="utf-8", errors="replace"))
            print(table(result), end="")
            # One line to compare runs with later (only checked values)
            print("loadtest-result " + json.dumps(result, separators=(",", ":")), file=sys.stderr)
    except Refused as error:
        what = "input" if argv[1] == "parameters" else "the server's answer is not a valid result, so it is not shown"
        print(f"::error::{what}: {error}")
        return 1
    except OSError:
        print("::error::no output of the server")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
