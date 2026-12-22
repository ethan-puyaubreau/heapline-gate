"""Reader for heapline records, format versions 1 and 2.

The format is described in heapline's docs/format.md: a comment line naming
the version, a header line and one line of values. Version 2 adds the
complete column. Any other version is refused, as that page asks of tools.

A record whose complete column is 0 is a snapshot: the last one a process
left before it was killed (by the OOM killer, for instance). It is read, with
complete set to False, since its peak is a lower bound of the true one.
"""

import re
from pathlib import Path
from typing import List, NamedTuple, Optional, Tuple, Union

MAGIC = "# heapline 2"
MAGIC_V1 = "# heapline 1"
COLUMNS_V1 = [
    "rank",
    "host",
    "pid",
    "job",
    "elapsed_s",
    "allocs",
    "frees",
    "peak_heap_bytes",
    "peak_heap_time_s",
    "live_heap_at_exit_bytes",
    "vmhwm_bytes",
    "vmrss_at_exit_bytes",
]
COLUMNS = COLUMNS_V1 + ["complete"]


class Record(NamedTuple):
    path: Path
    peak_heap_bytes: int
    live_heap_at_exit_bytes: int
    # False for a snapshot: the peak is a lower bound, and the live heap is
    # not the one at exit.
    complete: bool = True
    # Peak resident set size, a lower bound too in a snapshot. None when
    # heapline could not read it.
    vmhwm_bytes: Optional[int] = None


def read_record(path: Union[str, Path]) -> Record:
    """Parse one record file. Raises ValueError if it is not a valid one."""
    path = Path(path)
    # Only the first three lines are the record. heapline rewrites a snapshot
    # in place, so a process killed mid-write may leave bytes of an older,
    # longer one after them: those are ignored, even if they are not UTF-8.
    lines = [
        line.decode("utf-8").rstrip("\r")
        for line in path.read_bytes().split(b"\n")[:3]
    ]
    if lines[-1] == "":
        lines.pop()
    if not lines or not lines[0].startswith("# heapline"):
        raise ValueError("not a heapline record")
    magic = lines[0].strip()
    if magic not in (MAGIC, MAGIC_V1):
        raise ValueError("unsupported format version: %r" % magic)
    columns = COLUMNS if magic == MAGIC else COLUMNS_V1
    if len(lines) < 3 or lines[1].strip().split(",") != columns:
        raise ValueError("unexpected columns or missing values line")
    values = lines[2].strip().split(",")
    if len(values) != len(columns):
        raise ValueError("values line does not have %d fields" % len(columns))
    row = dict(zip(columns, values))
    complete = row.get("complete", "1")
    if complete not in ("0", "1"):
        raise ValueError("complete is neither 0 nor 1")
    try:
        peak = int(row["peak_heap_bytes"])
        live = int(row["live_heap_at_exit_bytes"])
    except ValueError:
        raise ValueError("peak or live heap is not an integer") from None
    # A negative heap would pass any budget.
    if peak < 0 or live < 0:
        raise ValueError("peak or live heap is negative")
    # heapline writes -1 when /proc/self/status has no VmHWM.
    vmhwm = row["vmhwm_bytes"]
    return Record(path, peak, live, complete == "1", int(vmhwm) if re.fullmatch("[0-9]+", vmhwm) else None)


def read_records(directory: Union[str, Path]) -> Tuple[List[Record], List[str]]:
    """Read every *.csv file of a directory.

    Returns the valid records and one message per file that was skipped.
    """
    records, errors = [], []
    for path in sorted(Path(directory).glob("*.csv")):
        try:
            records.append(read_record(path))
        except (OSError, ValueError) as e:
            errors.append("%s: %s" % (path.name, e))
    return records, errors
