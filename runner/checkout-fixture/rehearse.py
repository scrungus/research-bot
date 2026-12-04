"""Run the rendered roles in isolated rootless containers on loopback only."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from render import render, HERE
from collect import collect, kube
from fixture import FINAL, SEED
sys.path.insert(0,str(HERE.parents[1]))
from arc_lab import checkout_handoff as handoff, fixture_accounting

def pod(*args,**kwargs):
    return subprocess.check_output(["podman",*args],text=True,timeout=kwargs.pop("timeout",160),**kwargs).strip()

def main(artifacts, control="normal"):
    if control not in ("normal","no-worker-tmp","no-checker","startup-probe","startup-probe-no-tmp","startup-probe-ro-profile","startup-probe-bad-mcp"): raise ValueError("unknown control")
    operation=str(uuid4()); name="arc-rehearse-"+operation
    from startup_probe import job as probe_job
    probe=control.startswith("startup-probe")
    job=(probe_job if probe else render)(operation); spec=job["spec"]["template"]["spec"]
    roles={c["name"]:c for c in spec["initContainers"]+spec["containers"]}
    if control=="startup-probe-bad-mcp":
        args=roles["worker"]["args"]
        args[args.index('mcp_servers.arc.command="/arc-check/cargo-feedback"')]='mcp_servers.arc.command="/arc-check/absent"'
    volumes=[]; containers=[]
    def run(role,detach=False):
        c=roles[role]
        suffix="cli" if role=="worker" else "control" if role!="checker" else None
        image=c["image"]
        if suffix:
            expected=image.split("@")[1]
            if (artifacts/(suffix+".digest")).read_text().strip()!=expected: raise ValueError("digest mismatch")
            image=(artifacts/(suffix+".id")).read_text().strip()
            digest=pod("image","inspect","--format","{{.Id}}",image)
            if digest.removeprefix("sha256:")!=image.removeprefix("sha256:"): raise ValueError("local image mismatch")
        args=["run","--pull=never","--network","container:"+name+"-issuer" if role=="worker" else "none",
              "--read-only","--http-proxy=false","--user","65532:65532","--cap-drop","all","--security-opt","no-new-privileges",
              "--pids-limit","128","--timeout","150","--memory",c["resources"]["limits"]["memory"].replace("Mi","m"),
              "--cpus",str(int(c["resources"]["limits"]["cpu"][:-1])/1000) if c["resources"]["limits"]["cpu"].endswith("m") else "1",
              "--name",name+"-"+role]
        if role=="worker": args.append("--read-only-tmpfs=false")
        for m in c.get("volumeMounts",[]):
            if control in ("no-worker-tmp","startup-probe-no-tmp") and role=="worker" and m["name"]=="worker-tmp": continue
            args.extend(["-v",name+"-"+m["name"]+":"+m["mountPath"]+(":ro" if m.get("readOnly") or (control=="startup-probe-ro-profile" and role=="worker" and m["name"]=="profile") else ":U")])
        for e in c.get("env",[]): args+=["-e",e.get("name")+"="+e.get("value","fixture-pod-"+operation)]
        if "workingDir" in c: args+=["-w",c["workingDir"]]
        if detach: args+=["-d"]
        containers.append(name+"-"+role)
        return pod(*args,"--entrypoint",c["command"][0],image,*c["command"][1:],*c["args"])
    try:
        for v in spec["volumes"]:
            n=name+"-"+v["name"]
            pod("volume","create","--opt","type=tmpfs","--opt","device=tmpfs","--opt","o=size="+v["emptyDir"]["sizeLimit"].replace("Mi","m")+",nr_inodes=4096",n)
            volumes.append(n)
        # Podman unmounts tmpfs named volumes when the last user exits.
        # Kubernetes emptyDir lasts for the Pod lifetime; emulate that here.
        mounts=[arg for n in volumes for arg in ("-v",n+":/hold/"+n+":ro")]
        containers.append(name+"-keeper")
        pod("run","--pull=never","-d","--name",containers[-1],"--network=none","--read-only","--user","65532:65532",
            "--cap-drop=all","--security-opt=no-new-privileges","--timeout","180",*mounts,
            "--entrypoint","sleep",(artifacts/"control.id").read_text().strip(),"175")
        run("seed");run("issuer",True)
        if control!="no-checker": run("checker",True)
        for role in (("issuer",) if control=="no-checker" else ("issuer","checker")):
            readiness=roles[role]["startupProbe"]["exec"]["command"]
            for _ in range(20):
                if subprocess.run(["podman","exec",name+"-"+role,*readiness],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=5).returncode==0: break
                time.sleep(.2)
            else: raise RuntimeError("startup failed: "+role+" "+pod("logs",name+"-"+role)[-256:])
        if probe:
            try:
                output=run("worker")
                rc=0
            except subprocess.CalledProcessError as failure:
                output=failure.output
                rc=failure.returncode
            events=[json.loads(line) for line in output.splitlines()]
            expected={"startup-probe":"preflight_passed","startup-probe-no-tmp":"tmp_create",
                      "startup-probe-ro-profile":"profile_create","startup-probe-bad-mcp":"preflight_passed"}[control]
            if events[0].get("checkpoint")!=expected: raise ValueError("unexpected startup checkpoint")
            if control=="startup-probe":
                if rc or len(events)!=2 or events[1]["cli_checkpoint"]!="turn_completed" or events[1]["exit"]!=0 or [json.loads(line) for line in pod("logs",name+"-issuer").splitlines()]!=[{"loopback_headers":True},{"loopback_request":True}]:
                    raise ValueError("expected loopback handshake and response")
            elif control=="startup-probe-bad-mcp":
                if rc==0 or len(events)!=3 or not 0<len(events[2].get("synthetic_stderr",""))<=768 or pod("logs",name+"-issuer"): raise ValueError("expected early MCP failure")
            elif rc!=3 or len(events)!=1 or pod("logs",name+"-issuer"):
                raise ValueError("expected refusal before CLI launch")
            print(json.dumps(dict(control=control,events=events)))
            return
        if control=="no-checker":
            # A Job with the reviewed startup probe cannot admit the worker here.
            if subprocess.run(["podman","exec",name+"-keeper","test","-S","/hold/"+name+"-ipc/check.sock"]).returncode!=1:
                raise ValueError("absent-checker control inconclusive")
            print(json.dumps({"stage":"checker_not_ready","worker_started":False,"receipt":"unavailable"}))
            return
        try:
            report=json.loads(run("worker"))
        except subprocess.CalledProcessError as failure:
            if control!="no-worker-tmp": raise RuntimeError("worker failed; inspect classified supervisor evidence") from None
            raw=json.loads(failure.output)
            diagnostic=fixture_accounting.exit_diagnostic(raw,operation,"fixture-pod-"+operation,1)
            if not diagnostic or diagnostic["tmp"]!="tmp_unwritable" or raw.get("events"):
                raise ValueError("immediate-exit control inconclusive")
            print(json.dumps({"exit":1,"diagnostic":diagnostic,"receipt":"unknown"}))
            return
        if control!="normal": raise ValueError("negative control unexpectedly passed")
        if report["operation"]!=operation or report["pod_uid"]!="fixture-pod-"+operation or report["exit"]!=0: raise ValueError("worker exit unverified")
        evidence=fixture_accounting.verify(report,operation,"fixture-pod-"+operation)
        receipt=evidence["fixture_receipt"]
        issuer=json.loads(pod("logs",name+"-issuer"))
        if not receipt.get("usage") or issuer.get("diagnostic")!="E0308" or issuer["responses"]!=4: raise ValueError("fixture receipt unavailable")
        binding=json.loads(roles["collector"]["args"][1])
        frame=run("collector").encode()
        candidate=handoff.receive(frame,binding,SEED["src/main.rs"].encode())
        if candidate["source"]!=FINAL: raise ValueError("independent fixture comparison failed")
        summary={k:v for k,v in report.items() if k not in ("events",)}
        # Exercise the same collection entry point used by the in-cluster
        # dispatcher. Only kubelet object metadata and unavailable scrape are
        # simulated; all three log bodies came from the packaged containers.
        job_uid="fixture-job-"+operation
        kube_name=job["metadata"]["name"]; podname=kube_name+"-abc"
        owner=dict(kind="Job",name=kube_name,uid=job_uid,controller=True)
        def status(role):
            rc=int(pod("inspect","--format","{{.State.ExitCode}}",name+"-"+role))
            return dict(name=role,restartCount=0,state=dict(terminated=dict(exitCode=rc)))
        pobj=dict(metadata=dict(name=podname,namespace="arc",uid=report["pod_uid"],ownerReferences=[owner]),spec=spec,
                  status=dict(phase="Succeeded",initContainerStatuses=[status("worker")],containerStatuses=[status("collector")]))
        job["metadata"]["uid"]=job_uid
        job["status"]=dict(conditions=[dict(type="Complete",status="True")])
        logs=dict(collector=json.loads(frame),worker=report,issuer=issuer)
        def fixture_api(method,path,body=None,**kw):
            if path.endswith("selfsubjectreviews"): return dict(status=dict(userInfo=dict(username=kube.CONTROLLER)))
            if method!="GET": raise ValueError("unexpected fixture write")
            if path==kube.JOBS+"/"+kube_name: return job
            if "labelSelector" in path: return dict(items=[pobj])
            if "metrics.k8s.io" in path: raise RuntimeError("no kubelet scrape in Podman")
            if "/log?" in path: return logs[path.split("container=")[1].split("&")[0]]
            if path.endswith("/"+podname): return pobj
            raise ValueError("unexpected fixture path")
        proof=collect(operation,job_uid,artifacts,request=fixture_api)
        assert proof==collect(operation,job_uid,artifacts,request=fixture_api)
        print(json.dumps(dict(worker=summary,fixture_usage=receipt["usage"],candidate_sha256=handoff.checksum(candidate["source"].encode()),grader="exact synthetic source",issuer=issuer)))
    finally:
        for n in reversed(containers):
            pod("rm","--ignore","-f","-t","0",n)
        for n in reversed(volumes): pod("volume","rm",n)
if __name__=="__main__": main(Path(sys.argv[1]).resolve(),*sys.argv[2:])
