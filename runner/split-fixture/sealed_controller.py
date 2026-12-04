"""One synthetic Job, one authenticated terminal return, no log or attach API."""
import json
from pathlib import Path
import time
from arc_lab import patch_executor as kube
from sealed_return import render, ROLE


def check_fields(expected, actual):
    if isinstance(expected,dict):
        return isinstance(actual,dict) and all(k in actual and check_fields(v,actual[k]) for k,v in expected.items())
    if isinstance(expected,list):
        return isinstance(actual,list) and len(actual)==len(expected) and all(check_fields(a,b) for a,b in zip(expected,actual))
    return type(expected) is type(actual) and expected==actual


def run(operation, pem):
    who=kube.api("POST","/apis/authentication.k8s.io/v1/selfsubjectreviews",
                 {"apiVersion":"authentication.k8s.io/v1","kind":"SelfSubjectReview"},expected=201)
    if who["status"]["userInfo"]["username"]!=kube.CONTROLLER:
        raise ValueError("unexpected dispatcher")
    job=render(operation,pem)
    kube.api("POST",kube.JOBS+"?dryRun=All",job,expected=201)
    created=kube.api("POST",kube.JOBS,job,expected=201)
    uid=created["metadata"]["uid"]
    name=job["metadata"]["name"]
    url=kube.JOBS+"/"+name
    try:
        for _ in range(60):
            observed=kube.api("GET",url)
            if observed["metadata"]["uid"]!=uid or not check_fields(job,observed):
                raise ValueError("job identity changed")
            if observed.get("status",{}).get("succeeded")==1:
                break
            if observed.get("status",{}).get("failed"):
                raise ValueError("collector failed")
            time.sleep(1)
        else:
            raise ValueError("collector deadline")
        podname=kube.owned_pod(kube.api,name,uid)
        pod=kube.api("GET","/api/v1/namespaces/arc/pods/"+podname)
        spec=pod["spec"]
        c,=spec["containers"]
        if not check_fields(job["spec"]["template"]["spec"],spec) or spec.get("initContainers") or spec.get("ephemeralContainers"):
            raise ValueError("collector spec mismatch")
        if set(c)-set(job["spec"]["template"]["spec"]["containers"][0])-{"terminationMessagePath","terminationMessagePolicy"} or c.get("terminationMessagePath")!="/dev/termination-log" or c.get("terminationMessagePolicy")!="File":
            raise ValueError("unexpected collector configuration")
        status,=pod["status"]["containerStatuses"]
        terminal=status["state"]["terminated"]
        if pod["status"]["phase"]!="Succeeded" or status["name"]!=ROLE or status["restartCount"] or terminal["exitCode"]:
            raise ValueError("untrusted terminal")
        if len(terminal["message"])>512:
            raise ValueError("oversize return")
        return dict(operation=operation,job=uid,pod=pod["metadata"]["uid"],frame=json.loads(terminal["message"]))
    finally:
        kube.api("DELETE",url,{"apiVersion":"v1","kind":"DeleteOptions","preconditions":{"uid":uid},
                 "propagationPolicy":"Foreground"},expected=(200,202))
