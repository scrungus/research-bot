import base64
import contextlib
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from uuid import uuid4
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import ed25519,x25519

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"runner/split-fixture"))
import projected_input as p

class ProjectedInput(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db=sqlite3.connect(Path(self.tmp.name)/"ledger")
        self.addCleanup(self.db.close)
        self.src=b"synthetic private source marker"
        self.op,self.job,self.pod=[str(uuid4()) for _ in range(3)]
        self.plan=p.scope(self.op,hashlib.sha256(self.src).hexdigest(),100)
        self.key=x25519.X25519PrivateKey.generate()
        self.sign=ed25519.Ed25519PrivateKey.generate()
        self.peer=dict(namespace="arc",operation=self.op,job=self.job,pod=self.pod,
                       key=p.public(self.key),projection=p.projection(self.plan))
        p.admit(self.db,self.plan,0)
    def issue(self,**kw):
        args=dict(db=self.db,plan=self.plan,peer=self.peer,expected_job=self.job,signer=self.sign,source=self.src,now=1)
        return p.secret_for(**(args|kw))
    def test_receive_reopen_and_no_plaintext_surfaces(self):
        stream=io.StringIO()
        with contextlib.redirect_stdout(stream),contextlib.redirect_stderr(stream):
            secret=self.issue()
            raw=base64.b64decode(secret["data"]["envelope"])
            args=(self.plan,self.peer,self.job,self.key,self.sign.public_key(),raw,self.tmp.name,2)
            self.assertEqual(p.take(*args),self.src)
            with self.assertRaises(FileExistsError):p.take(*args)
        self.assertEqual(stream.getvalue(),"")
        for view in (raw,json.dumps(secret).encode(),json.dumps(p.projection(self.plan)).encode(),p.public(self.key)):
            self.assertNotIn(self.src,view)
        reopened=sqlite3.connect(Path(self.tmp.name)/"ledger")
        with self.assertRaises(ValueError):self.issue(db=reopened)
        reopened.close()
    def test_claim_is_narrow_and_authenticated(self):
        for peer in (self.peer|{"namespace":"elsewhere"},self.peer|{"operation":str(uuid4())},
                     self.peer|{"projection":{}},self.peer|{"job":str(uuid4())}):
            with self.assertRaises(ValueError):self.issue(peer=peer)
        with self.assertRaises(ValueError):self.issue(source=b"other")
        with self.assertRaises(ValueError):self.issue(now=100)
        raw=base64.b64decode(self.issue()["data"]["envelope"])
        for peer,signer,when,wire in [(self.peer,self.sign,100,raw),(self.peer|{"pod":str(uuid4())},self.sign,2,raw),
            (self.peer,ed25519.Ed25519PrivateKey.generate(),2,raw),(self.peer,self.sign,2,raw[:-1]+bytes([raw[-1]^1]))]:
            with self.assertRaises((InvalidSignature,ValueError)):
                p.take(self.plan,peer,self.job,self.key,signer.public_key(),wire,self.tmp.name,when)
        self.assertFalse((Path(self.tmp.name)/"claimed").exists())
    def test_failed_delivery_cleanup_and_replacement(self):
        contract=p.volume_contract(self.plan)
        self.assertEqual([m["name"] for m in contract["mounts"]["worker"]],["checkout"])
        self.assertEqual([m["name"] for m in contract["mounts"]["key-init"]],["bootstrap"])
        secret=self.issue()
        name=self.plan["projection"]; uid=str(uuid4())
        objects={("arc",name):(uid,secret)}
        def delete(verb,path,options):
            self.assertEqual(verb,"DELETE")
            self.assertEqual(path,"/api/v1/namespaces/arc/secrets/"+name)
            if objects["arc",name][0]!=options["preconditions"]["uid"]:
                raise ValueError("replacement")
            del objects["arc",name]
        with self.assertRaises(ValueError):p.cleanup_secret(delete,self.plan,str(uuid4()))
        self.assertTrue(objects)
        p.cleanup_secret(delete,self.plan,uid)
        self.assertFalse(objects)
        with self.assertRaises(ValueError):self.issue()
