"""Immutable program for one synthetic action. Only registered source states are admissible."""
import hashlib
import json
from pathlib import Path
import resource
import sys
import time
from uuid import UUID

BASE = "def sample():\n    return 1\n"
BROKEN = "def sample(:\n    return 2\n"
FIXED = "def sample():\n    return 2\n"
STEPS = (("edit", BASE, BROKEN), ("check", BROKEN, BROKEN), ("repair", BROKEN, FIXED))
REV = hashlib.sha256(("sample.py\0" + BASE).encode()).hexdigest()


def digest(source):
    return hashlib.sha256(source.encode()).hexdigest()


def run(raw, work):
    if len(raw.encode()) > 2048:
        raise ValueError("step input exceeds 2048 bytes")
    frame = json.loads(raw)
    if set(frame) != {"operation", "index", "revision", "path", "replacement", "prior", "action"}:
        raise ValueError("unexpected frame")
    if str(UUID(frame["operation"])) != frame["operation"] or frame["revision"] != REV or frame["path"] != "sample.py":
        raise ValueError("unregistered snapshot")
    i = frame["index"]
    if type(i) is not int or not 0 <= i < len(STEPS):
        raise ValueError("unregistered step")
    action, initial, final = STEPS[i]
    source = BASE if frame["replacement"] is None else frame["replacement"]
    if source != initial or digest(source) != frame["prior"] or frame["action"] != action:
        raise ValueError("stale or unregistered input")
    start = time.monotonic_ns()
    path = work / "sample.py"
    with path.open("x") as out:
        out.write(source)
    diagnostic = None
    if action == "check":
        try:
            compile(path.read_bytes(), "sample.py", "exec")
        except SyntaxError:
            diagnostic = "SyntaxError"
    else:
        path.write_text(final)
    source = path.read_text()
    action_us = (time.monotonic_ns()-start)//1000
    usage = resource.getrusage(resource.RUSAGE_SELF)
    cgroup = {}
    cg = Path("/sys/fs/cgroup")
    try:
        import os
        if str(os.getpid()) in (cg/"cgroup.procs").read_text().split():
            cpu = dict(line.split() for line in (cg/"cpu.stat").read_text().splitlines())
            cgroup = {k:int(cpu[k]) for k in ("usage_usec","throttled_usec") if k in cpu}
            if (cg/"memory.peak").is_file(): cgroup["memory_peak_bytes"] = int((cg/"memory.peak").read_text())
    except (OSError,ValueError):
        pass
    return dict(operation=frame["operation"], index=i, source=source, diagnostic=diagnostic,
                prior=frame["prior"], candidate=digest(source),
                metrics=dict(cgroup=cgroup or None,action_us=action_us, action_start_ns=start,
                             process_cpu_us=round((usage.ru_utime+usage.ru_stime)*1e6),
                             process_peak_rss_kib=usage.ru_maxrss))


if __name__ == "__main__":
    print(json.dumps(run(sys.argv[1], Path("/work"))))
