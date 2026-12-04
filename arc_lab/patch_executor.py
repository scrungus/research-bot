"""CPU-only structured edit transport. Inputs come from an admitted operator task."""
import os
import re
import hashlib
import json
from pathlib import Path
import time
import uuid

from runner.developer.controller import SECURITY, api
from . import source_edits
from .bounded_loop import digest

ROOT = Path(__file__).resolve().parent
# Run exactly the same codec on both executors. Candidate text is data.
PROGRAM = (ROOT / "source_edits.py").read_text() + """
import json
import sys
packet = json.loads(sys.argv[1])
print(json.dumps(apply(packet['base'], packet['proposal']), ensure_ascii=True))
"""
JOBS = "/apis/batch/v1/namespaces/arc/jobs"
IMAGE = "docker.io/library/python@sha256:1475c4f5b6bcb7d35e57661d6f5d7429ec4041275633c15f2b49350ac898276d"
CONTROLLER = "system:serviceaccount:arc-controller:arc-k3s-dispatch"


class Rejected(RuntimeError):
    """A verified terminal worker failed its contract."""


def identity(operation):
    if str(uuid.UUID(operation)) != operation:
        raise ValueError("canonical operation UUID required")
    return "arc-edit-" + operation


def objects(operation, payload):
    name = identity(operation)
    meta = dict(name=name, namespace="arc", labels={"app.kubernetes.io/name": "arc-edit"})
    container = dict(name="worker", image=IMAGE, imagePullPolicy="IfNotPresent",
                     command=["python", "-I", "-B", "-c", PROGRAM], args=[payload.decode()],
                     resources=dict(requests={"cpu":"250m","memory":"256Mi","ephemeral-storage":"128Mi"},
                                    limits={"cpu":"1","memory":"512Mi","ephemeral-storage":"1Gi"}),
                     securityContext=dict(allowPrivilegeEscalation=False, readOnlyRootFilesystem=True,
                                          capabilities=dict(drop=["ALL"])))
    pod = dict(restartPolicy="Never", serviceAccountName="arc-workload",
               automountServiceAccountToken=False, enableServiceLinks=False,
               securityContext=SECURITY, containers=[container])
    job = dict(apiVersion="batch/v1", kind="Job", metadata=meta, spec=dict(
        parallelism=1, completions=1, activeDeadlineSeconds=45, ttlSecondsAfterFinished=3600, backoffLimit=0, template=dict(metadata=dict(labels=meta["labels"]), spec=pod)))
    return job


def save(path, data):
    from .snapshot_run import checkpoint
    checkpoint(path, data)


def owned_pod(request, name, job_uid, optional=False):
    pods = request("GET", "/api/v1/namespaces/arc/pods?labelSelector=batch.kubernetes.io%2Fcontroller-uid%3D"+job_uid)["items"]
    if not pods and optional:
        return None
    if len(pods) != 1 or not any(ref.get("uid")==job_uid and ref.get("controller") is True
            for ref in pods[0]["metadata"].get("ownerReferences", [])):
        raise RuntimeError("ambiguous worker pod")
    pod = pods[0]
    podname = pod["metadata"]["name"]
    if not re.fullmatch(re.escape(name) + r"-[a-z0-9]+", podname):
        raise RuntimeError("unexpected pod name")
    return podname


def observed_metrics(request, podname):
    sample = None
    try:
        metrics = request("GET", "/apis/metrics.k8s.io/v1beta1/namespaces/arc/pods/"+podname)
        rows = [c for c in metrics["containers"] if c["name"] == "worker"]
        if len(rows)==1:
            sample = dict(timestamp=metrics["timestamp"],window=metrics["window"],usage=rows[0]["usage"])
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        pass
    return sample


def kubernetes(operation, payload, directory, request=None):
    request = request or api
    name = identity(operation)
    job = objects(operation, payload)
    # Check the controller identity before sending any source.
    who = request("POST", "/apis/authentication.k8s.io/v1/selfsubjectreviews",
                  {"apiVersion":"authentication.k8s.io/v1","kind":"SelfSubjectReview"}, expected=201)
    if who["status"]["userInfo"]["username"] != CONTROLLER:
        raise ValueError("unapproved controller identity")
    response = request("POST", JOBS, job, expected=201)
    job_uid = response["metadata"]["uid"]
    try:
        save(directory/"Job.json", dict(name=name, uid=job_uid))
        deadline = time.monotonic() + 55
        sample = None
        polls = 0
        while time.monotonic() < deadline:
            state = request("GET", JOBS + "/" + name)
            if state["metadata"]["uid"] != job_uid:
                raise RuntimeError("job identity changed")
            conditions = state.get("status", {}).get("conditions", [])
            terminal = [c["type"] for c in conditions if c.get("status") == "True"
                        and c["type"] in ("Complete","Failed")]
            if terminal:
                break
            if polls % 5 == 0:
                podname = owned_pod(request,name,job_uid,optional=True)
                if podname:
                    current = observed_metrics(request,podname)
                    if current:
                        sample = current
                        save(directory/f"sample-{polls}.json",sample)
            polls += 1
            time.sleep(1)
        else:
            raise TimeoutError("worker terminal state unavailable")
        save(directory/"terminal.json", dict(job_uid=job_uid, conditions=terminal))
        podname = owned_pod(request,name,job_uid)
        sample = observed_metrics(request,podname) or sample
        save(directory/"metrics.json", dict(last_sample=sample))
        if terminal != ["Complete"]:
            raise Rejected("worker terminal failure")
        # Log is one JSON object, parsed by the scoped controller API helper.
        return request("GET", "/api/v1/namespaces/arc/pods/"+podname+"/log?container=worker&limitBytes=131072")
    finally:
        request("DELETE", JOBS+"/"+name, {"apiVersion":"v1","kind":"DeleteOptions",
                "propagationPolicy":"Foreground","preconditions":{"uid":job_uid}}, expected=(200,202))
        until = time.monotonic() + 15
        while time.monotonic() < until:
            remaining = request("GET", JOBS+"/"+name, expected=(200,404))
            if remaining is None:
                save(directory/"cleanup.json", dict(job_uid=job_uid, removed=True))
                break
            if remaining["metadata"]["uid"] != job_uid:
                raise RuntimeError("job identity changed during cleanup")
            time.sleep(0.5)
        else:
            raise TimeoutError("worker cleanup unconfirmed")



def execute(operation, packet, directory):
    identity(operation)
    base = packet["base"]
    if base["path"] not in ("src/main.rs","src/lib.rs"):
        raise ValueError("unregistered path")
    if digest(base["source"].encode()) != base["base_sha256"] or len(base["source"].encode()) > source_edits.MAX_SOURCE:
        raise ValueError("invalid registered source")
    expected = source_edits.apply(base, packet["proposal"])
    payload = json.dumps(packet,ensure_ascii=True).encode()
    if len(payload)>96000:
        raise ValueError("worker input size")
    directory.mkdir(mode=0o700)  # durable replay fence, including ambiguous creates
    save(directory/"intent.json", dict(operation=operation,executor="k3s",
         input_sha256=hashlib.sha256(payload).hexdigest()))
    actual = kubernetes(operation,payload,directory)
    if actual != expected:
        raise Rejected("worker artifact differs from scoped edit")
    save(directory/"candidate.json", actual)
    return actual


def selection(revision):
    """Operator-owned mapping, hash pinned; absence preserves released profiles."""
    path = os.environ.get("ARC_WORKER_EXECUTORS_FILE")
    pin = os.environ.get("ARC_WORKER_EXECUTORS_SHA256")
    if path is None and pin is None:
        return "podman"
    if not path or not pin:
        raise ValueError("executor registry requires file and digest")
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != pin:
        raise ValueError("executor registry changed")
    mapping = json.loads(raw)
    if mapping.get("version") != 1 or set(mapping) != {"version","environments"}:
        raise ValueError("invalid executor registry")
    backend = mapping["environments"].get(revision)
    if backend not in ("podman","k3s"):
        raise ValueError("no approved executor for environment")
    return backend


def preflight():
    if not all((Path("/run/arc-api")/item).is_file() for item in ("token","ca.crt")):
        raise ValueError("k3s requires scoped in-cluster controller")
    who = api("POST", "/apis/authentication.k8s.io/v1/selfsubjectreviews",
              {"apiVersion":"authentication.k8s.io/v1","kind":"SelfSubjectReview"}, expected=201)
    if who["status"]["userInfo"]["username"] != CONTROLLER:
        raise ValueError("unapproved controller identity")
    # Server validates the exact Job and namespace without starting a pod.
    from uuid import uuid4
    probe = objects(str(uuid4()), b"{}")
    api("POST", JOBS+"?dryRun=All", probe, expected=201)


def bind(db, revision, executor):
    """A campaign cannot silently change transport for an already-bound environment."""
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS worker_executor_bindings "
                   "(revision TEXT PRIMARY KEY, executor TEXT NOT NULL)")
        db.execute("INSERT OR IGNORE INTO worker_executor_bindings VALUES (?,?)",
                   (revision,executor))
        current = db.execute("SELECT executor FROM worker_executor_bindings WHERE revision=?",
                             (revision,)).fetchone()[0]
        if current != executor:
            raise ValueError("campaign executor binding differs; approve a new environment revision")
