"""Offline Jobs API double. Each admitted Job starts a fresh tokenless rootless container."""
import json
from pathlib import Path
import re
import subprocess
import time
from uuid import uuid4, uuid5, UUID

import step
from render import render


class JobsFixture:
    def __init__(self, root, operation, checkpoint):
        self.root = root
        self.operation = operation
        self.save = checkpoint
        self.candidate = step.BASE
        self.deadline = time.monotonic() + 45
        self.next = 0
        self.rows = []
        self.jobs = {}

    def create(self, job):
        name = job["metadata"]["name"]
        if name in self.jobs:
            raise ValueError("duplicate Job")
        worker = job["spec"]["template"]["spec"]["containers"][0]
        uid = str(uuid4())
        pod_uid = str(uuid4())
        self.jobs[name] = (uid, pod_uid, None)
        cidfile = self.root/(name+".cid")
        before = time.monotonic_ns()
        try:
            out = subprocess.run(["podman","run","--pull=never","--cidfile",str(cidfile),"--name",name,"--network=none",
                "--http-proxy=false","--read-only","--user","65532:65532","--cap-drop=ALL",
                "--security-opt=no-new-privileges","--pids-limit=32","--cpus=0.5","--memory=384m",
                "--tmpfs","/work:rw,mode=1777,size=16m","--timeout=45","--entrypoint","python",
                worker["image"],*worker["command"][1:],*worker["args"]],stdin=subprocess.DEVNULL,
                capture_output=True,timeout=55,check=True)
            if len(out.stdout)>4096:
                raise ValueError("oversized terminal result")
            result = json.loads(out.stdout)
            wall = (time.monotonic_ns()-before)//1000
            startup = (result["metrics"].pop("action_start_ns")-before)//1000
            if not 0 <= startup <= wall: raise ValueError("incompatible monotonic clocks")
            result["metrics"]["launch_to_action_us"] = startup
            self.jobs[name] = (uid, pod_uid, (result,wall))
            return uid
        finally:
            if cidfile.exists():
                cid = cidfile.read_text().strip()
                if not re.fullmatch(r"[a-f0-9]{64}",cid):
                    raise ValueError("unresolved container identity")
                subprocess.run(["podman","rm","--ignore","-f","-t","0",cid],check=True,stdout=subprocess.DEVNULL,timeout=10)

    def request(self, verb, path, body=None):
        jobs = "/apis/batch/v1/namespaces/arc/jobs"
        pods = "/api/v1/namespaces/arc/pods"
        if verb == "POST" and path == jobs:
            return {"uid":self.create(body)}
        for name,(uid,pod_uid,terminal) in list(self.jobs.items()):
            pod = name+"-mock"
            if verb == "GET" and path == jobs+"/"+name:
                return {"uid":uid,"complete":terminal is not None}
            if verb == "GET" and path == pods+"?labelSelector=batch.kubernetes.io%2Fcontroller-uid%3D"+uid:
                return [{"name":pod,"uid":pod_uid,"owner":uid}]
            if verb == "GET" and path == pods+"/"+pod+"/log?container=worker&limitBytes=4096":
                return terminal
            if verb == "DELETE" and path == jobs+"/"+name and body == {"preconditions":{"uid":uid}}:
                del self.jobs[name]
                return
        raise ValueError("unregistered simulated API request")

    def action(self, index, action):
        if time.monotonic() >= self.deadline or index != self.next or index >= len(step.STEPS) or action != step.STEPS[index][0]:
            raise ValueError("duplicate or unordered step")
        job_id = str(uuid5(UUID(self.operation),str(index)))
        job = render(job_id)
        worker = job["spec"]["template"]["spec"]["containers"][0]
        for key in ("stdin","stdinOnce","tty"):
            worker.pop(key)
        worker["command"][-1] = Path(step.__file__).read_text()
        frame = dict(operation=self.operation,index=index,revision=step.REV,path="sample.py",
                     action=action,prior=step.digest(self.candidate),
                     replacement=None if self.candidate==step.BASE else self.candidate)
        worker["args"] = [json.dumps(frame)]
        name = job["metadata"]["name"]
        self.save(self.root,f"step-{index}-intent.json",dict(name=name,frame=frame))
        jobs = "/apis/batch/v1/namespaces/arc/jobs"
        pods = "/api/v1/namespaces/arc/pods"
        uid = self.request("POST",jobs,job)["uid"]
        if self.request("GET",jobs+"/"+name) != {"uid":uid,"complete":True}:
            raise ValueError("ambiguous Job terminal")
        pod, = self.request("GET",pods+"?labelSelector=batch.kubernetes.io%2Fcontroller-uid%3D"+uid)
        if pod["owner"] != uid or pod["name"] != name+"-mock":
            raise ValueError("ambiguous Pod owner")
        pod_uid = pod["uid"]
        result,wall = self.request("GET",pods+"/"+pod["name"]+"/log?container=worker&limitBytes=4096")
        expected = step.STEPS[index][2]
        diagnostic = "SyntaxError" if action=="check" else None
        if (result["operation"],result["index"],result["prior"],result["source"],result["candidate"],result["diagnostic"]) != (
                self.operation,index,frame["prior"],expected,step.digest(expected),diagnostic):
            raise ValueError("invalid terminal artifact")
        row=dict(name=name,job_uid=uid,pod_uid=pod_uid,container="worker",roundtrip_us=wall,
                 kube_sample=None,**result)
        self.save(self.root,f"step-{index}-result.json",row)
        self.request("DELETE",jobs+"/"+name,{"preconditions":{"uid":uid}})
        self.rows.append(row)
        self.candidate=expected
        self.next+=1
        return {"diagnostic":diagnostic} if diagnostic else {action:True}
