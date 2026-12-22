"""heapline-gate: run a command under heapline and check its heap against budgets."""

import argparse
import csv
import json
import os
import re
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from .records import Record, read_records

# name, max_peak bytes, percent over the baseline, max_live bytes, max_rss bytes
Budget = Tuple[str, Optional[int], Optional[Fraction], Optional[int], Optional[int]]
# One budget of the JSON report: see evaluate.
Result = Dict[str, Any]

UNITS = {"B": 1, "KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "TiB": 2**40}


def parse_size(text: str) -> int:
    """'1048576', '512MiB' or '1.5GiB' to a number of bytes."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(B|KiB|MiB|GiB|TiB)?\s*", text)
    if not m:
        raise ValueError("bad size %r (use bytes, KiB, MiB, GiB or TiB)" % text)
    # Fraction, not float: exact, and no OverflowError on a huge number.
    return int(Fraction(m.group(1)) * UNITS[m.group(2) or "B"])


def parse_peak(text: str) -> Tuple[Optional[int], Optional[Fraction]]:
    """A size, or '+5%' over the baseline: returns (bytes, None) or (None, percent)."""
    m = re.fullmatch(r"\s*\+(\d+(?:\.\d+)?)%\s*", text)
    if m:
        # Fraction keeps the limit exact: 1000 +12.5% is 1125, not 1124.
        return None, Fraction(m.group(1))
    return parse_size(text), None


def read_budgets(path: str) -> List[Budget]:
    """Read name,max_peak[,max_live][,max_rss] rows; lines starting with # are comments.

    Returns (name, max_peak bytes or None, percent over the baseline or None,
    max_live bytes or None, max_rss bytes or None) tuples.
    """
    # utf-8-sig: spreadsheets on Windows save a byte order mark.
    with open(path, newline="", encoding="utf-8-sig") as f:
        lines = [line for line in f if not line.lstrip().startswith("#")]
    reader = csv.DictReader(lines)
    if not reader.fieldnames or not {"name", "max_peak"} <= set(reader.fieldnames):
        raise ValueError("%s: the header must contain name and max_peak" % path)
    budgets: List[Budget] = []
    for row in reader:
        name = row["name"].strip()
        if not name:
            raise ValueError("%s: a row has no name" % path)
        if name in (b[0] for b in budgets):
            raise ValueError("%s: %s has two budgets" % (path, name))
        max_peak, percent = parse_peak(row["max_peak"] or "")
        live = (row.get("max_live") or "").strip()
        rss = (row.get("max_rss") or "").strip()
        budgets.append((name, max_peak, percent, parse_size(live) if live else None, parse_size(rss) if rss else None))
    # With no budget, every record would go unchecked and the gate pass.
    if not budgets:
        raise ValueError("%s: no budget" % path)
    return budgets


def record_name(name: str) -> "re.Pattern[str]":
    """The file names run gives the records of NAME: NAME.PID.csv."""
    return re.compile(re.escape(name) + r"\.\d+\.csv")


def size(n: int) -> str:
    """1536 to '1.5 KiB': the largest unit that keeps the number at 1 or more."""
    for unit in ("TiB", "GiB", "MiB", "KiB"):
        if n >= UNITS[unit]:
            return "%.1f %s" % (n / UNITS[unit], unit)
    return "%d B" % n


def evaluate(
    budgets: List[Budget], records: List[Record], baseline: List[Record]
) -> Tuple[List[Result], Set[Path]]:
    """Compare every budget with the records of its name.

    Returns (results, claimed): one dict per budget, and the paths of the
    records that a budget covers. The status of a result is "ok", "fail",
    "incomplete", "no_record" or "no_baseline"; its sizes are in bytes.
    """

    # Anything else in the directory is not ours.
    def records_of(name: str, among: List[Record]) -> List[Record]:
        pattern = record_name(name)
        return [r for r in among if pattern.fullmatch(r.path.name)]

    def snapshots(among: List[Record]) -> List[str]:
        return [r.path.name for r in among if not r.complete]

    claimed: Set[Path] = set()
    results: List[Result] = []
    for name, max_peak, percent, max_live, max_rss in budgets:
        result: Result = {
            "name": name,
            "status": "no_record",
            "verdict": "NO RECORD",
            "peak": None,
            # True when a process left a snapshot: the peak is a lower bound.
            "peak_is_minimum": False,
            "max_peak": max_peak,
            "baseline_peak": None,
            "baseline_is_minimum": False,
            "margin_percent": None if percent is None else float(percent),
            "live": None,
            "max_live": max_live,
            "rss": None,
            "max_rss": max_rss,
            "over": [],
        }
        results.append(result)
        mine = records_of(name, records)
        claimed.update(r.path for r in mine)
        if not mine:
            continue
        # A snapshot is all that is left of a process killed before its exit:
        # its true peak is at least the one recorded. It fails a budget it
        # already exceeds, and can never pass one.
        killed = snapshots(mine)
        peak = max(r.peak_heap_bytes for r in mine)
        # A snapshot's live heap is not the one at exit.
        live = max((r.live_heap_at_exit_bytes for r in mine if r.complete), default=None)
        rss = max((r.vmhwm_bytes for r in mine if r.vmhwm_bytes is not None), default=None)
        result.update(peak=peak, peak_is_minimum=bool(killed), live=live, rss=rss)
        # The limit is exact unless the baseline holds a snapshot; it is then
        # a lower bound, which a peak below it still respects.
        exact_limit = True
        theirs = records_of(name, baseline)
        no_baseline = percent is not None and not theirs
        if percent is not None and theirs:
            base_peak = max(r.peak_heap_bytes for r in theirs)
            max_peak = int(base_peak * (100 + percent) / 100)
            exact_limit = not snapshots(theirs)
            result.update(max_peak=max_peak, baseline_peak=base_peak, baseline_is_minimum=not exact_limit)
        over: List[Tuple[str, int, bool]] = []
        unknown: List[str] = []
        # Without a baseline there is no limit on the peak, but the others hold.
        if max_peak is not None and peak > max_peak:
            if exact_limit:
                over.append(("peak", peak - max_peak, bool(killed)))
            else:
                unknown.append("baseline %s did not exit (killed?)" % ", ".join(snapshots(theirs)))
        if max_live is not None and live is not None and live > max_live:
            over.append(("live at exit", live - max_live, False))
        if max_rss is not None:
            no_rss = [r.path.name for r in mine if r.vmhwm_bytes is None]
            if rss is not None and rss > max_rss:
                over.append(("resident set", rss - max_rss, bool(killed or no_rss)))
            elif no_rss:
                unknown.append("no resident set size in %s" % ", ".join(no_rss))
        if killed and not over:
            unknown.append("%s did not exit (killed?)" % ", ".join(killed))
        result["over"] = [{"what": what, "bytes": n, "is_minimum": minimum} for what, n, minimum in over]
        if over:
            # The excess, not both sizes: rounded, they may read the same.
            excess = ["%s over by %s%s" % (what, "at least " if minimum else "", size(n)) for what, n, minimum in over]
            result.update(status="fail", verdict="FAIL: " + "; ".join(excess))
        elif no_baseline:
            result.update(status="no_baseline", verdict="NO BASELINE")
        elif unknown:
            result.update(status="incomplete", verdict="INCOMPLETE: " + "; ".join(unknown))
        else:
            result.update(status="ok", verdict="ok")
    return results, claimed


def unreadable(directory: str, records: List[Record]) -> List[str]:
    """File names of the records of DIRECTORY that read_records skipped."""
    read = {r.path.name for r in records}
    return [p.name for p in Path(directory).glob("*.csv") if p.name not in read]


def allow_missing(results: List[Result], skipped: List[str]) -> None:
    """Mark the budgets without a record or a baseline as allowed.

    A budget with a file in SKIPPED stays missing: its program did run, and a
    process killed while heapline opened the record leaves an empty file.
    """
    for r in results:
        if r["status"] in ("no_record", "no_baseline"):
            pattern = record_name(r["name"])
            if not any(pattern.fullmatch(name) for name in skipped):
                r.update(status="allowed", verdict=r["verdict"] + " (allowed)")


def shown_peak(result: Result) -> str:
    return (">=" if result["peak_is_minimum"] else "") + size(result["peak"])


def shown_limit(result: Result) -> str:
    return "none" if result["max_peak"] is None else size(result["max_peak"])


def margin(result: Result) -> str:
    """' (+5% of 10.0 MiB)' for a budget relative to the baseline, else ''."""
    if result["baseline_peak"] is None:
        return ""
    at_least = "at least " if result["baseline_is_minimum"] else ""
    return " (+%g%% of %s%s)" % (result["margin_percent"], at_least, size(result["baseline_peak"]))


def text_report(results: List[Result]) -> str:
    lines = []
    for r in results:
        if r["status"] in ("no_record", "no_baseline", "allowed"):
            lines.append("%-30s %s" % (r["name"], r["verdict"]))
        else:
            lines.append(
                "%-30s peak %-10s budget %-10s %s%s"
                % (r["name"], shown_peak(r), shown_limit(r), r["verdict"], margin(r))
            )
    return "\n".join(lines)


def markdown_report(results: List[Result]) -> str:
    marks = {"ok": ":white_check_mark:", "fail": ":x:"}
    lines = ["| Name | Peak | Budget | Result |", "|---|---|---|---|"]
    for r in results:
        peak = budget = ""
        if r["status"] not in ("no_record", "no_baseline", "allowed"):
            peak, budget = shown_peak(r), shown_limit(r) + margin(r)
        # As code: a name such as __main__ would otherwise turn bold.
        cells = ("`%s`" % r["name"], peak, budget, "%s %s" % (marks.get(r["status"], ":warning:"), r["verdict"]))
        lines.append("| %s |" % " | ".join(cells))
    return "\n".join(lines)


def cmd_check(args: argparse.Namespace) -> int:
    try:
        budgets = read_budgets(args.budgets)
    except (OSError, ValueError) as e:
        print("heapline-gate: %s" % e, file=sys.stderr)
        return 2
    relative = [name for name, _, percent, _, _ in budgets if percent is not None]
    if relative and not args.baseline:
        print("heapline-gate: relative budgets need --baseline: %s" % ", ".join(relative), file=sys.stderr)
        return 2
    for directory in (args.records, args.baseline):
        if directory is not None and not Path(directory).is_dir():
            print("heapline-gate: %s is not a directory" % directory, file=sys.stderr)
            return 2
    records, errors = read_records(args.records)
    for error in errors:
        print("heapline-gate: skipped %s" % error, file=sys.stderr)
    baseline: List[Record] = []
    if args.baseline:
        baseline, errors = read_records(args.baseline)
        for error in errors:
            print("heapline-gate: skipped baseline %s" % error, file=sys.stderr)

    results, claimed = evaluate(budgets, records, baseline)
    unbudgeted = sorted(r.path.name for r in records if r.path not in claimed)
    if args.allow_missing:
        skipped = unreadable(args.records, records)
        if args.baseline:
            skipped += unreadable(args.baseline, baseline)
        allow_missing(results, skipped)
    statuses = {r["status"] for r in results}
    # A gate that saw nothing must not pass, even if every miss is allowed.
    if statuses & {"incomplete", "no_record", "no_baseline"} or statuses == {"allowed"}:
        code = 3
    else:
        code = 1 if "fail" in statuses else 0

    if args.format == "json":
        print(json.dumps({"exit_code": code, "budgets": results, "records_without_budget": unbudgeted}, indent=2))
    elif args.format == "markdown":
        print(markdown_report(results))
    else:
        print(text_report(results))
    if unbudgeted:
        print("heapline-gate: records without a budget: %s" % ", ".join(unbudgeted), file=sys.stderr)
    return code


def find_lib(env: Mapping[str, str]) -> Tuple[Optional[str], Optional[str]]:
    """Ask the dynamic linker which libheapline.so a command run with ENV would preload.

    Returns (absolute path, None), or (None, why not).
    """
    env = dict(env)
    # ld.so lists the libraries it would load, in its own search order
    # (LD_LIBRARY_PATH, its cache, ...), and runs nothing.
    env["LD_TRACE_LOADED_OBJECTS"] = "1"
    env["LD_PRELOAD"] = ":".join(["libheapline.so"] + ([env["LD_PRELOAD"]] if env.get("LD_PRELOAD") else []))
    # Should heapline ever run here, it must not leave a record where check looks.
    env.pop("HEAPLINE_OUTPUT", None)
    try:
        trace = subprocess.run(
            [sys.executable, "-c", ""], env=env, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, "cannot ask the dynamic linker: %s" % e
    # Only this line counts: ld.so exits 0 either way, and its stderr may
    # complain about other preloaded libraries even when it found ours.
    for line in os.fsdecode(trace.stdout).splitlines():
        line = line.lstrip()
        if line.startswith("libheapline.so => "):
            # "libheapline.so => /path/libheapline.so (0x...)"; the path may hold spaces.
            path = line[len("libheapline.so => "):].rpartition(" (0x")[0]
            if os.path.isabs(path) and os.path.isfile(path):
                return path, None
            return None, "the dynamic linker reported %r" % line
    # A static python makes ld.so print nothing at all.
    return None, os.fsdecode(trace.stderr).strip() or "the dynamic linker did not report libheapline.so"


def cmd_run(args: argparse.Namespace) -> int:
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        print("heapline-gate: no command given", file=sys.stderr)
        return 2
    lib = args.lib
    if lib is None:
        lib, error = find_lib(os.environ)
        if lib is None:
            print(
                "heapline-gate: cannot find libheapline.so (%s); install the heapline package or pass --lib" % error,
                file=sys.stderr,
            )
            return 2
        print("heapline-gate: using %s" % lib, file=sys.stderr)
    # Absolute, so that a program that changes directory still loads the
    # library and writes its record where check looks.
    lib = Path(lib).resolve()
    records = Path(args.records).resolve()
    if not lib.is_file():
        print("heapline-gate: %s is not a file" % lib, file=sys.stderr)
        return 2
    # ld.so splits LD_PRELOAD on spaces and colons: the child would run
    # without heapline. Checked after resolve, which follows symlinks.
    # (A Windows drive letter only matters to the tests run there.)
    if any(c in str(lib)[len(lib.drive):] for c in " :"):
        print(
            "heapline-gate: %s holds a space or a colon, which LD_PRELOAD cannot carry; copy the library elsewhere" % lib,
            file=sys.stderr,
        )
        return 2
    name = args.name or os.path.basename(command[0])
    # heapline expands % sequences and does not create directories, so such
    # a name would never give a record that check finds.
    if not re.fullmatch(r"[\w.+-]+", name):
        print("heapline-gate: bad name %r (use letters, digits, '_', '.', '+' or '-')" % name, file=sys.stderr)
        return 2
    # check takes the highest peak of a name: an old record would stand in
    # for a run that writes none, a crash for instance, and let it pass.
    pattern = record_name(name)
    try:
        # heapline does not create the directory.
        records.mkdir(parents=True, exist_ok=True)
        old = sorted(p.name for p in records.iterdir() if pattern.fullmatch(p.name))
    except OSError as e:
        print("heapline-gate: cannot use %s: %s" % (records, e), file=sys.stderr)
        return 2
    if old:
        print(
            "heapline-gate: %s already holds records of %s (%s); remove them or use another --records directory"
            % (records, name, ", ".join(old)),
            file=sys.stderr,
        )
        return 2

    # Only the child sees these variables, never this process or its caller.
    env = dict(os.environ)
    env["LD_PRELOAD"] = ":".join([str(lib)] + ([env["LD_PRELOAD"]] if env.get("LD_PRELOAD") else []))
    env["HEAPLINE_OUTPUT"] = str(records / (name + ".%p.csv"))
    try:
        rc = subprocess.run(command, env=env).returncode
    except OSError as e:
        print("heapline-gate: cannot run %s: %s" % (command[0], e), file=sys.stderr)
        return 127
    return rc if rc >= 0 else 128 - rc


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="heapline-gate", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="run a command with heapline preloaded")
    run.add_argument(
        "--lib", help="path to libheapline.so (default: the one the dynamic linker finds, as the heapline package installs it)"
    )
    run.add_argument("--records", required=True, help="directory for the records")
    run.add_argument("--name", help="record name (default: the command's file name)")
    run.add_argument("command", nargs=argparse.REMAINDER, help="-- COMMAND [ARGS...]")
    run.set_defaults(func=cmd_run)

    check = sub.add_parser("check", help="compare records with a budget file")
    check.add_argument("--budgets", required=True, help="CSV: name,max_peak[,max_live][,max_rss]")
    check.add_argument("--records", required=True, help="directory written by run")
    check.add_argument("--baseline", help="directory of records that +N%% budgets are relative to")
    check.add_argument(
        "--allow-missing", action="store_true",
        help="accept a budget without a record or a baseline, as long as another one is checked",
    )
    check.add_argument(
        "--format", choices=("text", "json", "markdown"), default="text",
        help="how to print the results on stdout (default: text); markdown is a table for $GITHUB_STEP_SUMMARY",
    )
    check.set_defaults(func=cmd_check)

    args = parser.parse_args(argv)
    return args.func(args)
