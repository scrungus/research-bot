"""Synthetic CPU worker. Controller-only frames arrive on private stdin."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
import time
from uuid import UUID

BASE = "def sample():\n    return 1\n"
FINAL = "def sample():\n    return 2\n"
PATH = "sample.py"
REV = hashlib.sha256((PATH+"\0"+BASE).encode()).hexdigest()
CHECK = "import sample; assert sample.sample()==2"

def read():
    line=sys.stdin.buffer.readline(4097)
    if not line or len(line)>4096 or not line.endswith(b"\n"):
        raise ValueError("missing or oversized frame")
    return json.loads(line)

def emit(data):
    print(json.dumps(data),flush=True)

def main(workdir="/work",expected_operation=None):
    init=read()
    operation=init["operation"]
    if operation!=expected_operation or str(UUID(operation))!=operation or set(init)!={"operation","revision","path","cap"} or init["revision"]!=REV or init["path"]!=PATH:
        raise ValueError("invalid admission")
    cap=init["cap"]
    if not isinstance(cap,str) or len(cap)!=64: raise ValueError("invalid capability")
    start=time.monotonic()
    path=Path(workdir)/PATH
    with path.open("x") as f: f.write(BASE)
    emit({"ready":True})
    for seq,action in enumerate(("edit","check","finish"),1):
        req=read()
        if (set(req)!={"operation","cap","seq","action"} or not hmac.compare_digest(req["cap"],cap)
                or req["operation"]!=operation or req["seq"]!=seq or req["action"]!=action
                or time.monotonic()-start>=45):
            raise ValueError("refused action")
        if action=="edit":
            if path.read_text()!=BASE: raise ValueError("stale base")
            path.write_text(FINAL); emit({"edited":True})
        elif action=="check":
            # No task-provided command or code enters this fixed check.
            proc=subprocess.run([sys.executable,"-I","-B","-c",
                    "import sys;sys.path.insert(0,'/work');"+CHECK],cwd="/work",
                    stdin=subprocess.DEVNULL,capture_output=True,timeout=3)
            if proc.returncode: raise ValueError("fixture check failed")
            emit({"checked":True})
        else:
            used=[resource.getrusage(r) for r in (resource.RUSAGE_SELF,resource.RUSAGE_CHILDREN)]
            emit(dict(operation=operation,revision=REV,path=PATH,source=path.read_text(),
                      wall_usec=round((time.monotonic()-start)*1e6),
                      process_tree_user_usec=round(sum(r.ru_utime for r in used)*1e6),
                      process_tree_system_usec=round(sum(r.ru_stime for r in used)*1e6),
                      process_maxrss_kib=max(r.ru_maxrss for r in used)))
if __name__=="__main__":
    try: main(expected_operation=sys.argv[1])
    except (ValueError,KeyError,TypeError,TimeoutError): sys.exit("fixture action refused")
