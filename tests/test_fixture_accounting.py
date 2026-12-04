import tempfile
from pathlib import Path
from unittest import TestCase

from arc_lab import fixture_accounting as meter


class FixtureAccounting(TestCase):
    def test_missing_cgroup_retains_process_scope_and_fences_evidence(self):
        op="00000000-0000-4000-8000-000000000000"
        report=dict(version=1,fixture=True,operation=op,pod_uid="pod",container="worker",exit=0,
                    wall_usec=200,child_user_usec=11,child_system_usec=3,child_maxrss_kib=16,
                    events=[dict(type="thread.started",thread_id="fixture"),dict(type="turn.started"),
                            dict(type="turn.completed",usage=dict(input_tokens=10,output_tokens=2))])
        result=meter.verify(report,op,"pod")
        self.assertIsNone(result["supervisor"]["container_cpu_usage_usec"])
        self.assertEqual(result["supervisor"]["child_user_usec"],11)
        with tempfile.TemporaryDirectory() as tmp:
            path=meter.persist(Path(tmp),result)
            self.assertEqual(path,meter.persist(Path(tmp),result))
            with self.assertRaisesRegex(ValueError,"conflicting"): meter.persist(Path(tmp),dict(result,pod_uid="wrong"))
        for changed in (dict(events=[]),dict(pod_uid="other"),dict(exit=1),dict(child_maxrss_kib=None),dict(container_cpu_usage_usec=-1)):
            with self.assertRaises(ValueError): meter.verify(dict(report,**changed),op,"pod")

    def test_render_is_pinned_restricted_and_within_namespace_budget(self):
        import json
        import subprocess
        import sys
        folder=Path(__file__).resolve().parents[1]/"runner/checkout-fixture"
        op="00000000-0000-4000-8000-000000000001"
        job=json.loads(subprocess.check_output([sys.executable,str(folder/"render.py"),op]))
        self.assertEqual(job,json.loads((folder/"review-job.json").read_bytes()))
        self.assertEqual(job["metadata"]["namespace"],"arc")
        spec=job["spec"]["template"]["spec"]
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertEqual(spec["serviceAccountName"],"arc-workload")
        self.assertTrue(all(set(v)=={"name","emptyDir"} for v in spec["volumes"]))
        sidecars=[0,0]
        for c in spec["initContainers"]+spec["containers"]:
            self.assertRegex(c["image"],r"@sha256:[0-9a-f]{64}$")
            self.assertEqual(c["imagePullPolicy"],"Never")
            self.assertEqual(c["securityContext"]["capabilities"],{"drop":["ALL"]})
            self.assertTrue(c["securityContext"]["readOnlyRootFilesystem"])
            self.assertFalse(c["securityContext"]["allowPrivilegeEscalation"])
            limits=c["resources"]["limits"]
            self.assertEqual(c["resources"]["requests"]["cpu"],limits["cpu"])
            v=limits["cpu"]
            cpu=int(v[:-1]) if v.endswith("m") else int(v)*1000
            mem=int(limits["memory"][:-2])
            self.assertLessEqual(sidecars[0]+cpu,2000)
            self.assertLessEqual(sidecars[1]+mem,1024)
            if c.get("restartPolicy")=="Always":
                sidecars=[sidecars[0]+cpu,sidecars[1]+mem]

    def test_failed_job_saves_process_fallback_before_grading(self):
        import json
        import sys
        from unittest.mock import patch
        folder=Path(__file__).resolve().parents[1]/"runner/checkout-fixture"
        with patch.object(sys,"path",[str(folder),*sys.path]):
            import collect as reader
        op="00000000-0000-4000-8000-000000000001"
        job=reader.render(op)
        job["metadata"]["uid"]="job1"
        job["status"]=dict(conditions=[dict(type="Failed",status="True")])
        name=job["metadata"]["name"]
        pod=dict(metadata=dict(name=name+"-ab",uid="pod1",namespace="arc",ownerReferences=[
            dict(name=name,uid="job1",controller=True,kind="Job")]),spec=job["spec"]["template"]["spec"],
            status=dict(phase="Failed",initContainerStatuses=[dict(name="worker",restartCount=0,
                state=dict(terminated=dict(exitCode=1)))]))
        def api(method,path,*args,**kwargs):
            if path.endswith("/selfsubjectreviews"):
                return dict(status=dict(userInfo=dict(username=reader.kube.CONTROLLER)))
            if path.endswith("/"+name): return job
            if "labelSelector" in path: return dict(items=[pod])
            if "container=worker" in path: return dict(version=1,fixture=True,operation=op,pod_uid="pod1",
                container="worker",exit=1,diagnostic=dict(stage="cli_exit",stderr="missing_path",tmp="tmp_unwritable",checker_socket=True,issuer_listening=True),wall_usec=250,child_user_usec=11,child_system_usec=2,child_maxrss_kib=9)
            if "container=collector" in path: self.fail("collector never started")
            if "metrics.k8s.io" in path: raise RuntimeError("unavailable")
            return pod
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with self.assertRaisesRegex(ValueError,"worker failed"): reader.collect(op,"job1",root,api)
            data=json.loads((root/"resources"/("checkout-"+op+".json")).read_bytes())
            self.assertIsNone(data["supervisor"]["container_lifetime_memory_peak_bytes"])
            self.assertEqual(data["supervisor"]["child_maxrss_kib"],9)
            self.assertEqual(data["provider_usage_status"],"unknown")
            self.assertEqual(data["diagnostic"]["tmp"],"tmp_unwritable")
            self.assertIsNone(data["kubernetes_metrics"])
            self.assertFalse((root/("checkout-"+op+".json")).exists())
