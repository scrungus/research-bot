"""One approved deterministic CPU edit; no inference or arbitrary input program."""
import json
from pathlib import Path
import subprocess
from uuid import uuid4

from . import patch_executor as worker
from .bounded_loop import digest

ENV = "scoped-edit-cpu"
EVALUATOR = "synthetic-edit@1"
BASE = "fn main() { let sample = 1; }\n"
EXPECTED = "fn main() { let sample = 2; }\n"


def ready(executor):
    if executor == "podman":
        rootless = subprocess.check_output(["podman", "info", "--format", "{{.Host.Security.Rootless}}"],
                                           text=True, timeout=10).strip()
        if rootless != "true":
            raise ValueError("rootless Podman required")
        subprocess.run(["podman", "image", "exists", worker.IMAGE], check=True, timeout=10)
    elif executor == "k3s":
        worker.preflight()
    else:
        raise ValueError("explicit k3s or podman executor required")


def policy():
    return digest(json.dumps([worker.objects("00000000-0000-4000-8000-000000000000",b"{}"), BASE, EXPECTED],
                             sort_keys=True).encode())


def setup(lab, executor, allowance):
    if type(allowance) is not int or not 1 <= allowance <= 100:
        raise ValueError("job allowance must be 1–100")
    ready(executor)
    with lab.tx():
        lab.db.execute("CREATE TABLE IF NOT EXISTS edit_environment (name PRIMARY KEY, executor, policy, allowance, used)")
        lab.db.execute("INSERT OR IGNORE INTO edit_environment VALUES(?,?,?,?,0)",(ENV,executor,policy(),allowance))
        row = lab.db.execute("SELECT executor,policy,allowance FROM edit_environment WHERE name=?",(ENV,)).fetchone()
        if tuple(row) != (executor,policy(),allowance):
            raise ValueError("existing executor, policy or allowance differs")
    return dict(environment=ENV,executor=executor,evaluator=EVALUATOR)


def job(lab, prompt, evaluator):
    if not prompt.strip() or len(prompt.encode()) > 65536 or evaluator != EVALUATOR:
        raise ValueError("expected bounded prompt and approved edit evaluator")
    operation = str(uuid4())
    with lab.tx():
        row = lab.db.execute("SELECT executor,policy FROM edit_environment WHERE name=?",(ENV,)).fetchone()
        if not row or row[1] != policy():
            raise ValueError("operator setup required")
        executor = row[0]
        ready(executor)
        if lab.db.execute("UPDATE edit_environment SET used=used+1 WHERE name=? AND used<allowance",(ENV,)).rowcount != 1:
            raise ValueError("job allowance exhausted")
        lab.db.execute("CREATE TABLE IF NOT EXISTS edit_operations(id PRIMARY KEY,executor,prompt_sha,state)")
        lab.db.execute("INSERT INTO edit_operations VALUES(?,?,?,'admitted')",(operation,executor,digest(prompt.encode())))
    path = lab.home / ("edit-" + operation)
    base = dict(path="src/main.rs",source=BASE,base_sha256=digest(BASE.encode()))
    packet = dict(base=base,proposal=dict(path=base["path"],edits=[dict(old="sample = 1",new="sample = 2")]))
    if executor == "k3s":
        candidate = worker.execute(operation,packet,path)
    elif executor == "podman":
        path.mkdir(mode=0o700)
        argv = ["podman","run","--rm","--pull=never","--network=none","--http-proxy=false",
                "--user=65532:65532","--cap-drop=all","--security-opt=no-new-privileges",
                "--read-only","--pids-limit=16","--cpus=1","--memory=512m","--timeout=45",
                "--name",worker.identity(operation),worker.IMAGE,"python","-I","-B","-c",worker.PROGRAM,json.dumps(packet)]
        candidate = json.loads(subprocess.check_output(argv,timeout=55))
        worker.save(path/"candidate.json",candidate)
        worker.save(path/"metrics.json",dict(last_sample=None))
    else:
        raise ValueError("unknown executor")
    # Independent reference never enters the container. No candidate code runs.
    if candidate != dict(path=base["path"],base_sha256=base["base_sha256"],source=EXPECTED):
        raise ValueError("independent candidate comparison failed")
    result = dict(operation=operation,executor=executor,evaluator=evaluator,
                  candidate_sha256=digest(candidate["source"].encode()),verdict="passed")
    worker.save(path/"verdict.json",result)
    with lab.tx():
        lab.db.execute("UPDATE edit_operations SET state='passed' WHERE id=?",(operation,))
    return result
