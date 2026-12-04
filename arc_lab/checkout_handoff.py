"""Offline checkout collector wire contract. Only a trusted collector emits frames."""
import base64
import binascii
import hashlib
import json
import re
from uuid import UUID

from . import snapshot_artifact, tree_artifact
from .bounded_loop import encode
from .source_edits import MAX_SOURCE


def checksum(raw):
    return hashlib.sha256(raw).hexdigest()


def binding(operation, revision, environment, path, source):
    if (str(UUID(operation)) != operation or not re.fullmatch("[0-9a-f]{40}", revision)
            or not re.fullmatch("[0-9a-f]{64}", environment)
            or path not in ("src/main.rs", "src/lib.rs") or len(source) > MAX_SOURCE):
        raise ValueError("unsupported checkout binding")
    return dict(operation=operation, revision=revision, environment=environment,
                path=path, base_sha256=checksum(source))


def pack(binding, before, stopped_snapshot):
    """Trusted process only, with an immutable seed and no remaining writer."""
    path = binding["path"]
    source = tree_artifact.inspect(before)[path][1]
    result = tree_artifact.collect(before, stopped_snapshot, path)
    snapshot_artifact.candidate(path, source, binding["base_sha256"], result)
    return encode(dict(version=1, binding=binding, source_b64=base64.b64encode(result).decode(),
                       sha256=checksum(result)))


def receive(raw, expected, base):
    # Do not interpret worker chatter, multiple frames, missing bytes or extra fields.
    if not isinstance(raw, bytes) or len(raw) > 48000:
        raise ValueError("collector frame size")
    def unique(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("duplicate collector field")
        return value
    frame = json.loads(raw, object_pairs_hook=unique)
    if (not isinstance(frame, dict) or set(frame) != {"version","binding","sha256","source_b64"}
            or type(frame["version"]) is not int or frame["version"] != 1 or frame["binding"] != expected):
        raise ValueError("collector binding mismatch")
    try:
        data = base64.b64decode(frame["source_b64"], validate=True)
    except (ValueError, TypeError, binascii.Error) as exc:
        raise ValueError("invalid collector bytes") from exc
    if frame["sha256"] != checksum(data):
        raise ValueError("collector checksum mismatch")
    return snapshot_artifact.candidate(expected["path"],base,expected["base_sha256"],data)


def terminal_candidate(job, pod, job_uid, expected, source, frame):
    """Accept only the named collector's frame after kubelet reports both exits.

    job/pod must be freshly fetched through the scoped controller; frame comes
    from this pod's collector log. This function never settles provider usage.
    """
    name = "arc-checkout-" + expected["operation"]
    meta = job["metadata"]
    pod_meta = pod["metadata"]
    if (meta["name"] != name or meta["uid"] != job_uid or meta["namespace"] != "arc"
            or pod_meta["namespace"] != "arc"
            or not any(ref.get("controller") is True and ref.get("kind") == "Job"
                       and ref.get("name") == name and ref.get("uid") == job_uid
                       for ref in pod_meta.get("ownerReferences", []))):
        raise ValueError("checkout owner mismatch")
    conditions = {c["type"] for c in job["status"].get("conditions",[])
                  if c.get("status") == "True"}
    if "Complete" not in conditions or "Failed" in conditions or pod["status"]["phase"] != "Succeeded":
        raise ValueError("checkout job is not successfully terminal")
    for group, name in (("initContainerStatuses","worker"),("containerStatuses","collector")):
        statuses=[s for s in pod["status"].get(group,[]) if s.get("name")==name]
        if (len(statuses) != 1 or statuses[0].get("restartCount") != 0
                or statuses[0].get("state",{}).get("terminated",{}).get("exitCode") != 0):
            raise ValueError("checkout container exit missing or ambiguous")
    return receive(frame,expected,source)


def checkpoint_candidate(db, expected, job_uid, pod_uid, candidate, metrics):
    """Checkpoint only on an already-settled local operation. Never charge usage here.

    The caller owns the campaign writer lock and obtained candidate from the
    terminal collector. This evidence is input to the independent exact-tree gate.
    """
    if not job_uid or not pod_uid or candidate.get("path") != expected["path"] or candidate.get("base_sha256") != expected["base_sha256"]:
        raise ValueError("candidate does not match operation")
    operation=expected["operation"]
    with db:
        db.execute("BEGIN IMMEDIATE")
        receipt=db.execute("SELECT thread,input_total,output_total FROM codex_attempts WHERE operation=?",
                           (operation,)).fetchone()
        if not receipt or not receipt[0] or any(type(n) is not int or n < 0 for n in receipt[1:]):
            raise ValueError("attributable settled worker usage unavailable")
        worker=db.execute("SELECT role FROM codex_roles WHERE operation=?",(operation,)).fetchone()
        if not worker or worker[0] != "worker":
            raise ValueError("worker receipt required")
        db.execute("""CREATE TABLE IF NOT EXISTS checkout_candidates (
            operation TEXT PRIMARY KEY, identity BLOB NOT NULL, candidate BLOB NOT NULL, metrics BLOB)""")
        identity=encode(dict(binding=expected,job_uid=job_uid,pod_uid=pod_uid,receipt=receipt[0]))
        artifact=encode(candidate)
        db.execute("INSERT OR IGNORE INTO checkout_candidates VALUES(?,?,?,?)",
                   (operation,identity,artifact,encode(metrics)))
        stored=db.execute("SELECT identity,candidate FROM checkout_candidates WHERE operation=?",(operation,)).fetchone()
        if tuple(stored)!=(identity,artifact):
            raise ValueError("conflicting candidate replay")
    return checksum(artifact)


def collect(db, expected, source, job_uid, *, api, read_collector_log):
    """Read-only collection from an already admitted Job; caller controls cleanup.

    read_collector_log is a trusted bounded byte transport on the same verified
    cluster connection; it must never be a callback supplied by a worker.
    """
    from . import patch_executor as worker
    who=api("POST","/apis/authentication.k8s.io/v1/selfsubjectreviews",
            {"apiVersion":"authentication.k8s.io/v1","kind":"SelfSubjectReview"},expected=201)
    if who["status"]["userInfo"]["username"] != worker.CONTROLLER:
        raise ValueError("unapproved controller identity")
    name="arc-checkout-"+expected["operation"]
    job=api("GET",worker.JOBS+"/"+name)
    if job["metadata"]["uid"] != job_uid:
        raise ValueError("checkout owner mismatch")
    podname=worker.owned_pod(api,name,job_uid)
    pod=api("GET","/api/v1/namespaces/arc/pods/"+podname)
    pod_uid=pod["metadata"]["uid"]
    path="/api/v1/namespaces/arc/pods/"+podname+"/log?container=collector&limitBytes=48001"
    raw=read_collector_log(path,48001)
    candidate=terminal_candidate(job,pod,job_uid,expected,source,raw)
    # Pod log access is name-based. Recheck the UID before accepting its bytes.
    if api("GET","/api/v1/namespaces/arc/pods/"+podname)["metadata"]["uid"] != pod_uid:
        raise ValueError("pod changed during collection")
    metrics=worker.observed_metrics(api,podname)
    return checkpoint_candidate(db,expected,job_uid,pod_uid,candidate,metrics)
