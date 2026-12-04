"""Private stdio app-server and a separate persistent, networkless synthetic executor."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from worker import BASE, REV, PATH
from project_guidance import collect, for_model

HERE=Path(__file__).resolve().parent
PYTHON="docker.io/library/python@sha256:1475c4f5b6bcb7d35e57661d6f5d7429ec4041275633c15f2b49350ac898276d"
CLI="sha256:a1e07fd2c3e9f88505103a04ae2f6d8ddd38314036b40bb0b3f1359c1628b7f3"

def send(proc,obj):
    proc.stdin.write((json.dumps(obj)+"\n").encode());proc.stdin.flush()

def recv(proc):
    b=proc.stdout.readline(1<<20)
    if not b or len(b)>=1<<20: raise ValueError("missing or oversized transport frame")
    return json.loads(b)

def checkpoint(root,name,value):
    target=root/name
    with target.open("x") as f:
        json.dump(value,f,sort_keys=True);f.flush();os.fsync(f.fileno())

def main(directory,operation,discrete=False,checkout=None,commit=None):
    from uuid import UUID
    if str(UUID(operation))!=operation: raise ValueError("canonical operation required")
    if (checkout is None)!=(commit is None): raise ValueError("checkout and commit are a pair")
    guidance=collect(checkout,commit,PATH) if checkout is not None else None
    if guidance:
        body=BASE.encode()
        algorithm="sha1" if len(commit)==40 else "sha256"
        expected=hashlib.new(algorithm,b"blob "+str(len(body)).encode()+b"\0"+body).hexdigest()
        if guidance["target_blob"]!=expected:
            raise ValueError("guidance belongs to a different fixture snapshot")
    root=directory/operation
    root.mkdir(mode=0o700)  # Existing intent, including ambiguous exit, never relaunches.
    checkpoint(root,"intent.json",dict(operation=operation,revision=REV,path=PATH,max_actions=3 if discrete else 2,deadline_seconds=45))
    prefix="arc-split-"+operation
    names=[]; children=[]
    def spawn(role,image,argv,network="none",tmp=()):
        name=prefix+"-"+role; names.append(name)
        args=["podman","run","--pull=never","--http-proxy=false","--read-only","--user","65532:65532",
              "--cap-drop=ALL","--security-opt=no-new-privileges","--network",network,"--pids-limit","64",
              "--cpus","0.5","--memory","384m","--timeout","65","--name",name,"-i"]
        for directory in tmp: args+=["--tmpfs",directory+":rw,mode=1777,size=16m"]
        proc=subprocess.Popen(args+["--entrypoint",argv[0],image,*argv[1:]],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
        children.append(proc);return proc
    try:
        issuer=spawn("issuer",PYTHON,["python","-I","-B","-c",(HERE/"issuer.py").read_text(), *(["discrete"] if discrete else [])])
        if recv(issuer)!={"ready":True}: raise ValueError("issuer unavailable")
        if discrete:
            from discrete import JobsFixture
            jobs=JobsFixture(root,operation,checkpoint)
        else:
            wk=spawn("worker",PYTHON,["python","-I","-B","-c",(HERE/"worker.py").read_text(),operation],tmp=["/work"])
            cap=secrets.token_hex(32)
            send(wk,dict(operation=operation,revision=REV,path=PATH,cap=cap))
            if recv(wk)!={"ready":True}: raise ValueError("worker admission failed")
        args=["/bin/codex","-a","never"]
        for feat in ("shell_tool","plugins","multi_agent","multi_agent_v2","view_image"):args+=["--disable",feat]
        for setting in ('model_provider="fixture"','model_providers.fixture.name="fixture"',
                        'model_providers.fixture.base_url="http://127.0.0.1:8787/v1"','model_providers.fixture.wire_api="responses"',
                        'web_search="disabled"'):args+=["-c",setting]
        server=spawn("server",CLI,args+["app-server","--listen","stdio://"],"container:"+names[0],["/work","/profile"])
        send(server,dict(id=1,method="initialize",params=dict(clientInfo=dict(name="arc_fixture",version="1"),capabilities=dict(experimentalApi=True))))
        if recv(server).get("id")!=1: raise ValueError("app-server initialization failed")
        send(server,dict(method="initialized"))
        actions={"arc_fixture_edit":"edit","arc_fixture_check":"check"}
        if discrete: actions["arc_fixture_repair"]="repair"
        tools=[dict(name=k,description="Fixed synthetic "+v,inputSchema=dict(type="object",properties={},additionalProperties=False)) for k,v in actions.items()]
        send(server,dict(id=2,method="thread/start",params=dict(cwd="/work",model="gpt-6-luna",modelProvider="fixture",allowProviderModelFallback=False,approvalPolicy="never",sandbox="read-only",ephemeral=True,dynamicTools=tools)))
        thread=turn=None; seq=0; seen=set();usage=None
        while True:
            m=recv(server)
            if "error" in m: raise ValueError("RPC error "+str(m["error"].get("code")))
            p=m.get("params",{}); method=m.get("method")
            if m.get("id")==2 and "result" in m:
                thread=m["result"]["thread"]["id"]
                inputs=[]
                if guidance:
                    inputs.append(dict(type="text",text=for_model(guidance),text_elements=[]))
                inputs.append(dict(type="text",text="Use the registered edit, check the candidate, then repair the reported error." if discrete else "Run the two registered fixture actions.",text_elements=[]))
                send(server,dict(id=3,method="turn/start",params=dict(threadId=thread,input=inputs)))
            elif m.get("id")==3 and "result" in m: turn=m["result"]["turn"]["id"]
            elif method=="item/tool/call":
                if p["threadId"]!=thread or p["turnId"]!=turn or p["callId"] in seen or p["arguments"]!={} or p["tool"] not in actions or seq>=len(actions):
                    raise ValueError("unbound tool request")
                seen.add(p["callId"]); seq+=1
                if discrete:
                    reply=jobs.action(seq-1,actions[p["tool"]])
                else:
                    send(wk,dict(operation=operation,cap=cap,seq=seq,action=actions[p["tool"]]))
                    reply=recv(wk)
                send(server,dict(id=m["id"],result=dict(success=True,contentItems=[dict(type="inputText",text=json.dumps(reply))])))
            elif method=="thread/tokenUsage/updated" and p["threadId"]==thread and p["turnId"]==turn:
                usage=p["tokenUsage"]["total"]
            elif method=="turn/completed":
                if p.get("threadId")!=thread or p["turn"]["id"]!=turn or p["turn"]["status"]!="completed" or seq!=len(actions): raise ValueError("incomplete fixture turn: "+str((p["turn"]["status"],seq)))
                break
            elif method and "id" in m: raise ValueError("unregistered server request")
        if not usage or (usage["inputTokens"],usage["outputTokens"])!=(10*(seq+1),2*(seq+1)): raise ValueError("ambiguous fixture usage")
        if recv(issuer)!={"responses":seq+1,"input":10*(seq+1),"output":2*(seq+1)}: raise ValueError("issuer receipt mismatch")
        checkpoint(root,"provider.json",dict(operation=operation,thread=thread,turn=turn,usage=usage,synthetic=True))
        if discrete:
            # Fresh evaluator operates on the complete submitted one-file snapshot.
            evaluator=spawn("grader",PYTHON,["python","-I","-B","-c",
                "import sys,json; src=json.load(sys.stdin); assert set(src)=={'sample.py'}; ns={}; exec(compile(src['sample.py'],'sample.py','exec'),ns); assert type(ns['sample']()) is int and ns['sample']()==2"])
            send(evaluator,{"sample.py":jobs.candidate})
            evaluator.stdin.close()
            if evaluator.wait(timeout=10)!=0: raise ValueError("independent evaluator failed")
            try: jobs.action(2,"repair")
            except ValueError: pass
            else: raise AssertionError("duplicate accepted")
            result=dict(operation=operation,verdict="passed",candidate_sha256=jobs.rows[-1]["candidate"],
                        rows=[{k:v for k,v in r.items() if k!="source"} for r in jobs.rows],usage=usage)
            checkpoint(root,"verdict.json",result)
            print(json.dumps(result))
            return
        send(wk,dict(operation=operation,cap=cap,seq=3,action="finish"))
        evidence=recv(wk)
        if wk.wait(timeout=4)!=0 or evidence.pop("source")!="def sample():\n    return 2\n" or evidence["operation"]!=operation: raise ValueError("independent grade failed")
        evidence["candidate_sha256"]=hashlib.sha256(b"def sample():\n    return 2\n").hexdigest()
        checkpoint(root,"worker.json",evidence)
        checkpoint(root,"verdict.json",dict(operation=operation,verdict="passed",candidate_sha256=evidence["candidate_sha256"]))
        print(json.dumps(dict(verdict="passed",worker=evidence,provider_fixture=usage)))
    finally:
        for n in reversed(names):subprocess.run(["podman","rm","--ignore","-f","-t","0",n],stdout=subprocess.DEVNULL,timeout=15)
        for proc in children:proc.wait(timeout=5)
if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("evidence_directory",type=Path)
    parser.add_argument("operation")
    parser.add_argument("--discrete",action="store_true")
    parser.add_argument("--guidance-checkout",type=Path)
    parser.add_argument("--guidance-commit")
    ns=parser.parse_args()
    main(ns.evidence_directory,ns.operation,ns.discrete,ns.guidance_checkout,ns.guidance_commit)
