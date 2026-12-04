import io
import json
import tarfile
import unittest
from uuid import uuid4

from arc_lab import checkout_handoff as h


def tree(source, lock=b"fixed"):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as tar:
        for name, data in [("src/main.rs",source),("Cargo.lock",lock)]:
            info=tarfile.TarInfo(name)
            info.size=len(data)
            tar.addfile(info,io.BytesIO(data))
    return output.getvalue()


class CheckoutHandoff(unittest.TestCase):
    def test_exact_binding_and_inventory(self):
        bound=h.binding(str(uuid4()),"a"*40,"b"*64,"src/main.rs",b"before")
        frame=h.pack(bound,tree(b"before"),tree(b"after"))
        self.assertEqual(h.receive(frame,bound,b"before")["source"],"after")
        with self.assertRaises(ValueError): h.pack(bound,tree(b"before"),tree(b"after",b"other"))
        with self.assertRaises(ValueError): h.pack(bound,tree(b"before"),tree(b"before"))
        for invalid in [b"",frame+frame,frame[:-1],frame.replace(b'"version": 1',b'"version": 1,"version": 1'),
                        json.dumps(dict(json.loads(frame),sha256="0"*64)).encode()]:
            with self.assertRaises(ValueError): h.receive(invalid,bound,b"before")
        with self.assertRaises(ValueError): h.receive(frame,dict(bound,operation=str(uuid4())),b"before")

    def test_kubelet_fence_independent_of_candidate(self):
        bound=h.binding(str(uuid4()),"a"*40,"b"*64,"src/main.rs",b"before")
        frame=h.pack(bound,tree(b"before"),tree(b"after"))
        name="arc-checkout-"+bound["operation"]
        uid="fixture"
        job=dict(metadata=dict(name=name,namespace="arc",uid=uid),
                 status=dict(conditions=[dict(type="Complete",status="True")]))
        def stopped(name):
            return dict(name=name,restartCount=0,state=dict(terminated=dict(exitCode=0)))
        pod=dict(metadata=dict(namespace="arc",ownerReferences=[dict(controller=True,kind="Job",name=name,uid=uid)]),
                 status=dict(phase="Succeeded",initContainerStatuses=[stopped("worker")],containerStatuses=[stopped("collector")]))
        def read(): return h.terminal_candidate(job,pod,uid,bound,b"before",frame)
        self.assertEqual(read()["source"],"after")
        pod["status"]["initContainerStatuses"][0]["restartCount"]=1
        with self.assertRaisesRegex(ValueError,"exit missing"): read()
        pod["status"]["initContainerStatuses"][0]=stopped("worker")
        pod["metadata"]["ownerReferences"][0]["uid"]="replaced"
        with self.assertRaisesRegex(ValueError,"owner mismatch"): read()

    def test_known_usage_fenced_and_replay(self):
        import sqlite3
        from arc_lab import token_usage, role_profiles
        db=sqlite3.connect(":memory:")
        token_usage.campaign_scope(db,100)
        op=str(uuid4())
        bound=h.binding(op,"a"*40,"b"*64,"src/main.rs",b"before")
        candidate=h.receive(h.pack(bound,tree(b"before"),tree(b"after")),bound,b"before")
        token_usage.reserve(db,op,100,profile=role_profiles.selection("worker"))
        def checkpoint(candidate, uid="job-1"):
            return h.checkpoint_candidate(db,bound,uid,"pod-1",candidate,None)
        with self.assertRaisesRegex(ValueError,"usage unavailable"): checkpoint(candidate)
        token_usage.observe(db,op,"synthetic",dict(input_tokens=10,output_tokens=2))
        first=checkpoint(candidate)
        self.assertEqual(first,checkpoint(candidate))
        with self.assertRaisesRegex(ValueError,"conflicting"): checkpoint(candidate,"job-2")
        self.assertEqual(db.execute("SELECT count(*) FROM checkout_candidates").fetchone()[0],1)
        self.assertEqual(token_usage.summary(db)["known_tokens"],12)
        db.close()

    def test_collect_expected_container_and_reject_pod_replacement(self):
        import sqlite3
        from arc_lab import patch_executor, role_profiles, token_usage
        db = sqlite3.connect(":memory:")
        token_usage.campaign_scope(db,100)
        op = str(uuid4())
        token_usage.reserve(db,op,100,profile=role_profiles.selection("worker"))
        bound=h.binding(op,"a"*40,"b"*64,"src/main.rs",b"before")
        frame=h.pack(bound,tree(b"before"),tree(b"after"))
        name="arc-checkout-"+op
        owner=dict(controller=True,kind="Job",name=name,uid="job")
        podname=name+"-abc"
        podmeta=dict(name=podname,namespace="arc",uid="pod",ownerReferences=[owner])
        def stopped(name):
            return dict(name=name,restartCount=0,state=dict(terminated=dict(exitCode=0)))
        pod=dict(metadata=podmeta,status=dict(phase="Succeeded",initContainerStatuses=[stopped("worker")],
                                              containerStatuses=[stopped("collector")]))
        replace=False
        identity=patch_executor.CONTROLLER
        def api(method,path,body=None,**kw):
            if path.endswith("selfsubjectreviews"):
                return dict(status=dict(userInfo=dict(username=identity)))
            if method!="GET": self.fail("unexpected cluster write")
            if path==patch_executor.JOBS+"/"+name:
                return dict(metadata=dict(name=name,namespace="arc",uid="job"),
                            status=dict(conditions=[dict(type="Complete",status="True")]))
            if "labelSelector" in path: return dict(items=[pod])
            if "metrics.k8s.io" in path: raise RuntimeError("unavailable")
            self.assertEqual(path,"/api/v1/namespaces/arc/pods/"+podname)
            return pod
        def read(path,limit):
            self.assertEqual(path,"/api/v1/namespaces/arc/pods/"+podname+"/log?container=collector&limitBytes=48001")
            self.assertEqual(limit,48001)
            if replace: podmeta["uid"]="replacement"
            return frame
        def run(): return h.collect(db,bound,b"before","job",api=api,read_collector_log=read)
        with self.assertRaisesRegex(ValueError,"usage unavailable"): run()
        token_usage.observe(db,op,"synthetic",dict(input_tokens=9,output_tokens=1))
        self.assertEqual(run(),run())
        replace=True
        with self.assertRaisesRegex(ValueError,"pod changed"): run()
        identity="system:serviceaccount:arc-controller:arc-controller"
        with self.assertRaisesRegex(ValueError,"unapproved"): run()
        self.assertEqual(token_usage.summary(db)["known_tokens"],10)
        db.close()
