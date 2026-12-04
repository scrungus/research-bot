"""Synthetic return-only transport. The controller authenticates the collector via Kubernetes."""
import base64
import json
import os
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from uuid import UUID

ROLE = "collector"
IMAGE = "docker.io/library/python@sha256:1475c4f5b6bcb7d35e57661d6f5d7429ec4041275633c15f2b49350ac898276d"
OPTIONS = ["-pkeyopt","rsa_padding_mode:oaep","-pkeyopt","rsa_oaep_md:sha256","-pkeyopt","rsa_mgf1_md:sha256"]


def worker(operation, public_pem):
    """Plaintext and private fixture material never cross stdout."""
    from uuid import UUID
    source = b"candidate says passed: " + os.urandom(16)
    pod_uid = UUID(os.environ["ARC_POD_UID"])
    # No verdict supplied by the candidate is interpreted here.
    payload = b"ARC1" + UUID(operation).bytes + pod_uid.bytes + source
    with tempfile.NamedTemporaryFile(dir="/tmp") as pem:
        pem.write(public_pem.encode("ascii"))
        pem.flush()
        ciphertext = subprocess.run(["openssl","pkeyutl","-encrypt","-pubin","-inkey",pem.name,*OPTIONS],
            input=payload,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,check=True).stdout
    Path("/dev/termination-log").write_text(json.dumps({"ciphertext":base64.b64encode(ciphertext).decode("ascii")}))


def render(operation, public_pem):
    if str(UUID(operation)) != operation or len(public_pem)>900:
        raise ValueError("bad seal parameters")
    limits={"cpu":"250m","memory":"128Mi","ephemeral-storage":"32Mi"}
    code=Path(__file__).read_text()
    c=dict(name=ROLE,image=IMAGE,imagePullPolicy="Never",command=["python","-I","-B","-c",code],
           args=[operation,public_pem],env=[dict(name="ARC_POD_UID",valueFrom=dict(fieldRef=dict(fieldPath="metadata.uid")))],
           securityContext=dict(readOnlyRootFilesystem=True,allowPrivilegeEscalation=False,capabilities={"drop":["ALL"]}),
           resources=dict(requests=limits,limits=limits),volumeMounts=[dict(name="tmp",mountPath="/tmp")])
    spec=dict(serviceAccountName="arc-workload",automountServiceAccountToken=False,enableServiceLinks=False,
              restartPolicy="Never",securityContext=dict(runAsNonRoot=True,runAsUser=65532,runAsGroup=65532,
              fsGroup=65532,seccompProfile=dict(type="RuntimeDefault")),containers=[c],
              volumes=[dict(name="tmp",emptyDir=dict(sizeLimit="1Mi"))])
    return dict(apiVersion="batch/v1",kind="Job",metadata=dict(namespace="arc",name="arc-seal-"+operation),
                spec=dict(completions=1,parallelism=1,backoffLimit=0,activeDeadlineSeconds=45,ttlSecondsAfterFinished=300,
                          template=dict(spec=spec)))


def admit(db, operation, expires):
    if str(UUID(operation)) != operation or not time.time() < expires <= time.time()+600:
        raise ValueError("invalid admission expiry")
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS admission(op TEXT PRIMARY KEY, expires REAL NOT NULL, job TEXT, pod TEXT, consumed INTEGER NOT NULL DEFAULT 0)")
        db.execute("INSERT INTO admission(op,expires) VALUES(?,?)",(operation,expires))


def bind(db, operation, job_uid, pod_uid):
    # Only the authenticated controller may supply these identifiers.
    if any(str(UUID(x))!=x for x in (job_uid,pod_uid)):
        raise ValueError("invalid terminal identity")
    with db:
        updated=db.execute("UPDATE admission SET job=?,pod=? WHERE op=? AND job IS NULL AND expires>?",
                           (job_uid,pod_uid,operation,time.time()))
        if updated.rowcount!=1:
            raise ValueError("cannot bind this admission")


def receive(db, private_path, operation, job_uid, pod_uid, frame):
    """Caller supplies authenticated API provenance and the local admission database."""
    if set(frame)!={"ciphertext"} or not isinstance(frame["ciphertext"],str) or len(frame["ciphertext"])!=344:
        raise ValueError("invalid return envelope")
    wire=base64.b64decode(frame["ciphertext"],validate=True)
    if len(wire)!=256:
        raise ValueError("invalid ciphertext length")
    with db:
        db.execute("BEGIN IMMEDIATE")
        row=db.execute("SELECT expires, consumed FROM admission WHERE op=? AND job=? AND pod=?",
                       (operation,job_uid,pod_uid)).fetchone()
        if not row or row[1] or row[0]<=time.time():
            raise ValueError("unadmitted, expired or consumed")
        result=subprocess.run(["openssl","pkeyutl","-decrypt","-inkey",str(private_path),*OPTIONS],
            input=wire,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
        header=b"ARC1"+UUID(operation).bytes+UUID(pod_uid).bytes
        if result.returncode or not result.stdout.startswith(header) or len(result.stdout)>190:
            raise ValueError("unbound return")
        candidate=result.stdout[len(header):]
        db.execute("UPDATE admission SET consumed=1 WHERE op=?",(operation,))
    return candidate


if __name__=="__main__":
    import sys
    worker(*sys.argv[1:])
