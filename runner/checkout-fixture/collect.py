"""Collect an already-terminated synthetic Job using the scoped controller API."""
import argparse
import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from arc_lab import patch_executor as kube, checkout_handoff as handoff, fixture_accounting
from fixture import FINAL, SEED
from render import render

def matches(expected,actual):
    if isinstance(expected,dict):
        return isinstance(actual,dict) and all(k in actual and matches(v,actual[k]) for k,v in expected.items())
    if isinstance(expected,list):
        return isinstance(actual,list) and len(actual)==len(expected) and all(matches(a,b) for a,b in zip(expected,actual))
    return type(expected) is type(actual) and expected==actual

def reviewed_roles(planned,actual):
    if not matches(planned,actual): return False
    for kind in ("containers","initContainers"):
        for expected,observed in zip(planned[kind],actual[kind]):
            if set(observed)-set(expected)-{"terminationMessagePath","terminationMessagePolicy"}:
                return False
            if observed.get("terminationMessagePath","/dev/termination-log")!="/dev/termination-log":
                return False
            if observed.get("terminationMessagePolicy","File")!="File": return False
            for original,mount in zip(expected.get("volumeMounts",[]),observed.get("volumeMounts",[])):
                if original.get("readOnly",False)!=mount.get("readOnly",False): return False
                if set(mount)-set(original)-{"readOnly"}: return False
    return True

def collect(operation,job_uid,directory,request=kube.api,*,scoped=False):
    who=request("POST","/apis/authentication.k8s.io/v1/selfsubjectreviews",
                {"apiVersion":"authentication.k8s.io/v1","kind":"SelfSubjectReview"},expected=201)
    if who["status"]["userInfo"]["username"]!=kube.CONTROLLER: raise ValueError("wrong dispatcher")
    if scoped:
        from scoped_job import job
        template=job(operation)
    else:
        template=render(operation)
    name=template["metadata"]["name"]
    job=request("GET",kube.JOBS+"/"+name)
    if job["metadata"]["uid"]!=job_uid or not matches(template,job): raise ValueError("Job differs from submitted fixture")
    podname=kube.owned_pod(request,name,job_uid)
    path="/api/v1/namespaces/arc/pods/"+podname
    pod=request("GET",path)
    if not reviewed_roles(template["spec"]["template"]["spec"],pod["spec"]): raise ValueError("Pod fixture differs")
    uid=pod["metadata"]["uid"]
    def log(role):
        return request("GET",path+"/log?container="+role+"&limitBytes=48001")
    binding=json.loads(template["spec"]["template"]["spec"]["containers"][0]["args"][1])
    # Save separately even if the collector/grade or provider receipt failed.
    # Trust only an exact owned pod, a stopped immutable worker and its supervisor.
    if pod["status"].get("phase") not in ("Succeeded","Failed"):
        raise ValueError("fixture pod still running")
    if not any(r.get("uid")==job_uid and r.get("controller") is True and r.get("name")==name
               for r in pod["metadata"].get("ownerReferences",[])):
        raise ValueError("wrong pod owner")
    workers=[v for v in pod["status"].get("initContainerStatuses",[]) if v.get("name")=="worker"]
    code=None
    if len(workers)==1 and workers[0].get("restartCount")==0:
        code=workers[0].get("state",{}).get("terminated",{}).get("exitCode")
    measurements=None
    supervisor=None
    if type(code) is int:
        try:
            supervisor=log("worker")
            measurements=fixture_accounting.resources(supervisor,operation,uid,code)
        except (ValueError,RuntimeError,OSError):
            pass
    if request("GET",path)["metadata"]["uid"]!=uid: raise ValueError("Pod replaced during measurement")
    meterdir=directory/"resources"
    meterdir.mkdir(mode=0o700,exist_ok=True)
    resource_path=meterdir/("checkout-"+operation+".json")
    sample=kube.observed_metrics(request,podname)
    first=dict(operation=operation,job_uid=job_uid,pod_uid=uid,container="worker",exit=code,
               supervisor=measurements,kubernetes_metrics=sample)
    first["diagnostic"]=fixture_accounting.exit_diagnostic(supervisor,operation,uid,code)
    first["init_status"]={}
    for status in pod["status"].get("initContainerStatuses",[]):
        role=status.get("name")
        if role in ("seed","issuer","checker","worker"):
            state=status.get("state",{})
            first["init_status"][role]=next((s for s in ("terminated","waiting","running") if s in state),"unknown")
    first["provider_usage_status"]="unknown"
    if measurements is not None and code==0:
        try:
            first["fixture_receipt"]=fixture_accounting.verify(supervisor,operation,uid)["fixture_receipt"]
            first["provider_usage_status"]="observed_cli_terminal"
        except ValueError:
            pass
    if resource_path.exists():
        prior=json.loads(resource_path.read_bytes())
        if any(prior[k]!=first[k] for k in ("operation","job_uid","pod_uid","container","exit")):
            raise ValueError("conflicting resource identity")
        sample=prior["kubernetes_metrics"]
    else:
        fixture_accounting.persist(meterdir,first)
    if measurements is None: raise ValueError("terminal supervisor measurement unavailable")
    if code!=0: raise ValueError("worker failed; see retained resource evidence")
    if scoped:
        build=[r for r in pod["status"].get("initContainerStatuses",[]) if r.get("name")=="build"]
        if len(build)!=1 or build[0].get("restartCount")!=0 or build[0].get("state",{}).get("terminated",{}).get("exitCode")!=0:
            raise ValueError("independent fixed build did not complete")
    artifact=handoff.terminal_candidate(job,pod,job_uid,binding,SEED["src/main.rs"].encode(),json.dumps(log("collector")).encode())
    if artifact["source"]!=FINAL: raise ValueError("independent synthetic grade failed")
    report=fixture_accounting.verify(supervisor,operation,uid)
    issuer=log("issuer")
    if issuer!={"fixture":True,"responses":4,"input_tokens":40,"output_tokens":8,"diagnostic":"E0308"}:
        raise ValueError("unexpected mock issuer evidence")
    counters=report["fixture_receipt"]["usage"]
    if any(counters.get(k)!=issuer[k] for k in ("input_tokens","output_tokens")): raise ValueError("mock usage mismatch")
    report.update(job_uid=job_uid,collector=binding,candidate_sha256=handoff.checksum(artifact["source"].encode()),
                  kubernetes_metrics=sample)
    if request("GET",path)["metadata"]["uid"]!=uid: raise ValueError("Pod replaced during collection")
    return fixture_accounting.persist(directory,report)

if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("operation");parser.add_argument("job_uid");parser.add_argument("private_evidence_directory",type=Path)
    parser.add_argument("--scoped",action="store_true")
    args=parser.parse_args()
    print(collect(args.operation,args.job_uid,args.private_evidence_directory,scoped=args.scoped))
