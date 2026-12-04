"""Offline protocol fixture. No Kubernetes client, network listener, or Secret writer."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from uuid import UUID

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

LIMIT = 4096
POLICY = hashlib.sha256(b"arc/private-input/synthetic/sample.py/v1").hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def public(key):
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def scope(operation, candidate, expiry):
    if str(UUID(operation)) != operation or not re.fullmatch("[0-9a-f]{64}", candidate) or type(expiry) is not int:
        raise ValueError("bad scope")
    return dict(namespace="arc", operation=operation, policy=POLICY, candidate=candidate,
                path="sample.py", expiry=expiry, projection="arc-input-"+operation)


def projection(plan):
    """Fixed optional volume. Kubelet can start the key init before publication."""
    return dict(name="delivery",projected=dict(defaultMode=0o440,sources=[dict(secret=dict(
        name=plan["projection"],optional=True,items=[dict(key="envelope",path="envelope")]))]))


def check_peer(plan, peer, expected_job):
    # Production caller must construct peer from authenticated API reads and
    # verify the full reviewed Pod template, Job owner reference and init status.
    if (peer["namespace"],peer["job"],peer["operation"],peer["projection"]) != (
            "arc",expected_job,plan["operation"],projection(plan)):
        raise ValueError("peer mismatch")
    for uid in (peer["job"],peer["pod"]):
        if str(UUID(uid))!=uid:
            raise ValueError("invalid uid")
    if len(peer["key"])!=32:
        raise ValueError("bad recipient")
    return dict(**plan,job=expected_job,pod=peer["pod"],recipient=peer["key"].hex())


def admit(db, plan, now):
    if plan!=scope(plan["operation"],plan["candidate"],plan["expiry"]) or not now<plan["expiry"]<=now+120:
        raise ValueError("unapproved scope")
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS input_intent(op TEXT PRIMARY KEY, plan BLOB NOT NULL, claimed INTEGER DEFAULT 0)")
        db.execute("INSERT INTO input_intent(op,plan) VALUES(?,?)",(plan["operation"],canonical(plan)))


def secret_for(db, plan, peer, expected_job, signer, source, now):
    bound=check_peer(plan,peer,expected_job)
    if len(source)>LIMIT or hashlib.sha256(source).hexdigest()!=plan["candidate"] or now>=plan["expiry"]:
        raise ValueError("expired or different input")
    # Commit before producing a transferable envelope; a crash burns the intent.
    with db:
        if db.execute("UPDATE input_intent SET claimed=1 WHERE op=? AND plan=? AND claimed=0",
                      (plan["operation"],canonical(plan))).rowcount!=1:
            raise ValueError("unadmitted or already released")
    sender=x25519.X25519PrivateKey.generate()
    header=canonical(bound)
    key=derive(sender,peer["key"],header)
    nonce=os.urandom(12)
    body=public(sender)+nonce+AESGCM(key).encrypt(nonce,source,header)
    envelope=signer.sign(header+b"\x00"+body)+body
    return dict(apiVersion="v1",kind="Secret",type="Opaque",immutable=True,
                metadata=dict(name=plan["projection"],namespace="arc",ownerReferences=[
                    dict(apiVersion="batch/v1",kind="Job",name="arc-input-job-"+plan["operation"],uid=expected_job)]),
                data=dict(envelope=base64.b64encode(envelope).decode("ascii")))


def derive(private, peer_public, header):
    shared=private.exchange(x25519.X25519PublicKey.from_public_bytes(peer_public))
    return HKDF(algorithm=hashes.SHA256(),length=32,salt=hashlib.sha256(header).digest(),
                info=b"arc-synthetic-private-input-v1").derive(shared)


def take(plan, peer, job, recipient, trusted_signer, projected_bytes, claim_dir, now):
    """Trusted init only; input is already decoded by the kubelet projection."""
    if len(projected_bytes)>LIMIT+124 or len(projected_bytes)<124 or now>=plan["expiry"] or public(recipient)!=peer["key"]:
        raise ValueError("invalid projected input")
    header=canonical(check_peer(plan,peer,job))
    signature,body=projected_bytes[:64],projected_bytes[64:]
    trusted_signer.verify(signature,header+b"\x00"+body)
    key=derive(recipient,body[:32],header)
    source=AESGCM(key).decrypt(body[32:44],body[44:],header)
    if hashlib.sha256(source).hexdigest()!=plan["candidate"]:
        raise ValueError("different candidate")
    # The trusted init alone mounts claim_dir (per-Pod memory volume).
    with (Path(claim_dir)/"claimed").open("xb"):
        pass
    return source


def volume_contract(plan):
    """Review fixture for the relevant Pod fields, never an applyable manifest."""
    mem=lambda name: dict(name=name,emptyDir=dict(medium="Memory",sizeLimit="1Mi"))
    mount=lambda n,path,ro: dict(name=n,mountPath=path,readOnly=ro)
    return dict(volumes=[mem("bootstrap"),mem("checkout"),projection(plan)],
                mounts={"key-init":[mount("bootstrap","/bootstrap",False)],
                        "claim-init":[mount("bootstrap","/bootstrap",False),mount("delivery","/delivery",True),
                                      mount("checkout","/checkout",False)],
                        "worker":[mount("checkout","/checkout",True)]})


def cleanup_secret(api, plan, secret_uid):
    """Called by the owner, with a recorded UID; never delete a replacement."""
    if str(UUID(secret_uid))!=secret_uid:
        raise ValueError("bad cleanup identity")
    api("DELETE","/api/v1/namespaces/arc/secrets/"+plan["projection"],
        {"apiVersion":"v1","kind":"DeleteOptions","preconditions":{"uid":secret_uid}})
