import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from arc_lab import patch_executor as e


class WorkerExecutor(unittest.TestCase):
    def test_registry(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {}, clear=True):
            self.assertEqual(e.selection("a"),"podman")
            file = Path(temp)/"registry"
            file.write_text(json.dumps(dict(version=1,environments=dict(a="k3s",b="podman"))))
            os.environ.update(ARC_WORKER_EXECUTORS_FILE=str(file),ARC_WORKER_EXECUTORS_SHA256=e.digest(file.read_bytes()))
            self.assertEqual(e.selection("a"),"k3s")
            self.assertEqual(e.selection("b"),"podman")
            with self.assertRaises(ValueError): e.selection("c")
            file.write_text("{}")
            with self.assertRaises(ValueError): e.selection("a")

    def test_scoped_job(self):
        op = str(uuid4())
        name = e.identity(op)
        packet = dict(base=dict(source="before",path="src/main.rs",base_sha256=e.digest(b"before")),
                      proposal=dict(path="src/main.rs",edits=[dict(old="before",new="after")]))
        deleted = []
        def api(method,path,body=None,**kw):
            if path.endswith("selfsubjectreviews"):
                return dict(status=dict(userInfo=dict(username=e.CONTROLLER)))
            if method=="DELETE":
                deleted.append(body["preconditions"]["uid"])
                return {}
            if method=="POST":
                self.assertEqual(body["metadata"]["namespace"],"arc")
                if path==e.JOBS:
                    pod = body["spec"]["template"]["spec"]
                    self.assertFalse(pod["automountServiceAccountToken"])
                    self.assertEqual(pod["serviceAccountName"],"arc-workload")
                    self.assertEqual(json.loads(pod["containers"][0]["args"][0]),packet)
                    self.assertEqual(len(pod["containers"]),1)
                    self.assertEqual(pod["containers"][0]["command"],["python","-I","-B","-c",e.PROGRAM])
                else:
                    self.assertTrue(body["immutable"])
                    self.assertEqual(json.loads(body["data"]["request"]),packet)
                return dict(metadata=dict(uid="fixture-"+body["kind"]))
            if deleted and method=="GET": return None
            if path.startswith(e.JOBS):
                return dict(metadata=dict(uid="fixture-Job"),status=dict(conditions=[dict(type="Complete",status="True")]))
            if "labelSelector" in path:
                return dict(items=[dict(metadata=dict(name=name+"-abc",ownerReferences=[dict(uid="fixture-Job",controller=True)]))])
            if "metrics.k8s.io" in path: raise RuntimeError("metrics unavailable")
            self.assertIn("/log?",path)
            return e.source_edits.apply(packet["base"],packet["proposal"])
        with tempfile.TemporaryDirectory() as temp, patch.object(e,"api",api):
            out = Path(temp)/op
            self.assertEqual(e.execute(op,packet,out)["source"],"after")
            self.assertEqual(json.loads((out/"metrics.json").read_bytes()),dict(last_sample=None))
            self.assertEqual(deleted,["fixture-Job"])
            with self.assertRaises(FileExistsError): e.execute(op,packet,out)

    def test_binding_and_ambiguous_create(self):
        import sqlite3
        db = sqlite3.connect(":memory:")
        e.bind(db,"fixture","k3s")
        e.bind(db,"fixture","k3s")
        with self.assertRaisesRegex(ValueError,"binding differs"): e.bind(db,"fixture","podman")
        db.close()
        base = dict(path="src/main.rs",source="a",base_sha256=e.digest(b"a"))
        packet = dict(base=base,proposal=dict(path=base["path"],edits=[dict(old="a",new="b")]))
        requests=[]
        def missing(method,path,body=None,**kwargs):
            if path.endswith("selfsubjectreviews"):
                return dict(status=dict(userInfo=dict(username=e.CONTROLLER)))
            requests.append((method,path))
            raise TimeoutError("create ambiguous")
        op=str(uuid4())
        with tempfile.TemporaryDirectory() as temp, patch.object(e,"api",missing):
            path=Path(temp)/op
            with self.assertRaises(TimeoutError): e.execute(op,packet,path)
            with self.assertRaises(FileExistsError): e.execute(op,packet,path)
            self.assertEqual(requests,[("POST",e.JOBS)])
            self.assertFalse((path/"candidate.json").exists())

    def test_wrong_identity_never_submits(self):
        with tempfile.TemporaryDirectory() as temp:
            requests=[]
            def denied(method,path,body=None,**kw):
                requests.append(path)
                return dict(status=dict(userInfo=dict(username="system:serviceaccount:arc-controller:arc-controller")))
            with self.assertRaisesRegex(ValueError,"unapproved"):
                e.kubernetes(str(uuid4()),b"{}",Path(temp),denied)
            self.assertEqual(len(requests),1)
