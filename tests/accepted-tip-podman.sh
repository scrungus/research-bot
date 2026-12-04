#!/usr/bin/env bash
set -eu
umask 077
export ARC_TEST_SCENARIO=${1:-serial}
[[ $ARC_TEST_SCENARIO = serial || $ARC_TEST_SCENARIO = async || $ARC_TEST_SCENARIO = catalog ]]
cd "$(dirname "$0")/../runner"
export PYTHONPATH="$(pwd)/.." PYTHONDONTWRITEBYTECODE=1
export PATH="$HOME/.local/bin:$PATH"
stage=$(mktemp -d)
name=arc-disk-fixture-$(cat /proc/sys/kernel/random/uuid)
base=docker.io/library/alpine@sha256:644c1ad8fc45cc581ab1b5ea7ec1bebc9b037fd4801ad697ca124deb3f9c9332
cleanup(){
 if [[ $? != 0 ]]; then tail -8 "$stage/wrapper-diagnostics" 2>/dev/null || :; fi
 podman rm --ignore -f -t 0 "$name-issuer" >/dev/null
 podman volume rm "$name-work" >/dev/null 2>&1 || :
 podman rmi "localhost/$name-cli" >/dev/null 2>&1 || :
 rm -rf "$stage"
}
trap cleanup EXIT
test "$(podman info --format '{{.Host.Security.Rootless}}')" = true
mkdir "$stage/build" "$stage/site" "$stage/site/cgi-bin"
cp Containerfile.cli "$stage/build/Containerfile";cp source-edits.schema.json "$stage/build/"
cp ~/.local/bin/codex "$stage/build/"
echo "fd23df981d9e8453e0ce40dd40017ea0d171bc46d78e47dde3ce793ee31d9d63  $stage/build/codex"|sha256sum --status -c
cc -static -O2 -o "$stage/build/sentinel" sentinel.c
host="$(dirname "$(readlink -f "$HOME/.local/bin/codex")")/codex-code-mode-host"
cp -- "$host" "$stage/build/codex-code-mode-host"
echo "ce6427e9edfadc3bf1fbc0c60b4724eff534e4dabd1193185897c87ce5838da8  $stage/build/codex-code-mode-host" | sha256sum -c --status
echo 'COPY --chmod=0555 codex-code-mode-host /bin/codex-code-mode-host' >> "$stage/build/Containerfile"
podman build -q --pull=never --network=none --http-proxy=false -t "localhost/$name-cli" "$stage/build" </dev/null >/dev/null
python3 - "$stage/site" <<'PY'
from pathlib import Path
import json,sys
d=Path(sys.argv[1])
from campaigns.jev import product_worker
anchor=product_worker.ANCHOR.rstrip("\n")
guard='    if std::env::args().count() != 2 { return Err("usage: jev-engine DATABASE".into()); }'
action="*** Begin Patch\n*** Update File: snapshot/src/main.rs\n@@\n "+anchor+"\n+"+guard+"\n*** End Patch"
broken="    let _broken: u32 = true;"
def patch(old,new):
 return "*** Begin Patch\n*** Update File: snapshot/src/main.rs\n@@\n-"+old+"\n+"+new+"\n*** End Patch"
def edit(value):
 return "text(await tools.apply_patch("+json.dumps(value)+"))"
actions=[edit(action.replace(guard,broken)), "text(await tools.mcp__arc__cargo_check({}))",
         edit(patch(broken,guard)),None,edit(patch(guard,guard.replace("usage:","Usage:"))),None]
for i,action in enumerate(actions,1):
 item=(dict(id="call"+str(i),type="custom_tool_call",namespace="functions",name="exec",call_id="call_"+str(i),input=action)
       if action else dict(id="m",type="message",role="assistant",content=[dict(type="output_text",text="done")]))
 r=dict(id="resp"+str(i),status="completed",output=[item],usage=dict(input_tokens=10,output_tokens=2,total_tokens=12))
 events=[dict(type="response.created",response={"id":r["id"]}),dict(type="response.output_item.done",item=item,output_index=0),dict(type="response.completed",response=r)]
 (d/str(i)).write_text("".join("data: "+json.dumps(e)+"\n\n" for e in events))
PY
cat > "$stage/issuer.c" <<'C'
#define _GNU_SOURCE
#include <sys/socket.h>
#include <netinet/in.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <unistd.h>
int main(){int fd=socket(AF_INET,SOCK_STREAM,0),n=0;struct sockaddr_in a={.sin_family=AF_INET,.sin_port=htons(8787),.sin_addr={htonl(INADDR_LOOPBACK)}};if(bind(fd,(void*)&a,sizeof a)||listen(fd,8))return 2;
for(;;){int c=accept(fd,0,0);if(c<0)return 3;FILE*f=fdopen(c,"r+");char line[8192];int len=0;while(fgets(line,sizeof line,f)&&strcmp(line,"\r\n")){if(!strncasecmp(line,"content-length:",15))len=atoi(line+15);}if(len<=0||len>1000000){fclose(f);continue;}
char name[64];snprintf(name,sizeof name,"/tmp/req%d",++n);FILE*req=fopen(name,"w");for(int i=0;i<len;i++){int ch=fgetc(f);if(ch==EOF)return 4;fputc(ch,req);}fclose(req);if(n==3){char *data=calloc(len+1,1);FILE *prev=fopen(name,"r");fread(data,1,len,prev);fclose(prev);if(!strstr(data,"E0308")){fprintf(stderr,"diagnostic missing\n");n=6;}free(data);}snprintf(name,sizeof name,"/site/%d",n);FILE*body=fopen(name,"r");if(!body)return 9;fseek(body,0,SEEK_END);long size=ftell(body);rewind(body);dprintf(c,"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: %ld\r\nConnection: close\r\n\r\n",size);while(fgets(line,sizeof line,body))write(c,line,strlen(line));fclose(body);fclose(f);}}
C
cc -w -static -O2 -o "$stage/site/issuer" "$stage/issuer.c"
if [[ $ARC_TEST_SCENARIO = async ]]; then
 CGO_ENABLED=0 GO111MODULE=off GOPROXY=off GOTOOLCHAIN=local go build -o "$stage/site/issuer" ../tests/accepted-async-issuer.go
fi
chmod -R a+rX "$stage/site"
podman create --name "$name-issuer" --network none --read-only --user 65532:65532 --cap-drop ALL --security-opt no-new-privileges --tmpfs /tmp:mode=1777 "$base" /site/issuer </dev/null >/dev/null
podman cp "$stage/site" "$name-issuer:/site"
podman start "$name-issuer" </dev/null >/dev/null

export ARC_FIXTURE_ISSUER="$name-issuer" ARC_FIXTURE_IMAGE="localhost/$name-cli" ARC_FIXTURE_STAGE="$stage"
python3 - <<'GEN'
from pathlib import Path
import os
src=Path.cwd()
prod=(src/"preflight").read_text()
body=prod.split('       cc -static -Wall',1)[1].split('\n       exit\n',1)[0]
body=('cc -static -Wall'+body).replace('--volume "$profile_mount"','--tmpfs /profile:rw,mode=1777').replace('--network "$name" --dns none --no-hosts','--network "container:$ARC_FIXTURE_ISSUER"').replace('"localhost/$name-cli"','"$ARC_FIXTURE_IMAGE"').replace(' -c \'forced_login_method="chatgpt"\' -c \'model_provider="openai"\'',' -c \'model_provider="fixture"\' -c \'model_providers.fixture.name="fixture"\' -c \'model_providers.fixture.base_url="http://127.0.0.1:8787/v1"\' -c \'model_providers.fixture.wire_api="responses"\'')
assert 'model_provider="openai"' not in body
if os.environ["ARC_TEST_SCENARIO"] == "serial":
 marker='         tree_collect "$base"'
 assert body.count(marker)==1
 body=body.replace(marker,marker+'\n         python3 "$src/../tests/checkout-frame-fixture.py" "$root"')

header=prod[prod.index('restrictions=(-a'):prod.index('if ! "${run[@]}" "${fixture[@]}"')]
wrapper=Path(os.environ["ARC_FIXTURE_STAGE"])/"wrapper"
wrapper.write_text("""#!/bin/bash
set -eu
exec 2>>"$ARC_FIXTURE_STAGE/wrapper-diagnostics"
src="""+str(src)+"""
if [[ $1 = snapshot-clean || $1 = check-launcher ]]; then exec "$src/preflight" "$@"; fi
if [[ $1 = shared-plan ]]; then shift; set -- plan "$@"; fi
test "$1:$2" = "plan:--snapshot-v1"
root=$HOME/.local/state/arc-snapshot-v1/$3
snapshot=$3; name=arc-snapshot-$3
shift 3; set -- plan "$@"
stage=$root/stage; mkdir "$stage"
source "$src/snapshot-handoff"
base=docker.io/library/alpine@sha256:644c1ad8fc45cc581ab1b5ea7ec1bebc9b037fd4801ad697ca124deb3f9c9332
flags=(--read-only --cap-drop all --security-opt no-new-privileges --http-proxy=false --log-driver=none)
proxy=
"""+header+body)
if os.environ.get("ARC_CHECKOUT_LIMIT_FIXTURE") == "1":
 assert os.environ["ARC_TEST_SCENARIO"] == "serial"
 handoff=(src/"snapshot-handoff").read_text()
 assert handoff.count("--memory 2g --cpus 2") == 2
 limited=wrapper.with_name("limited-handoff")
 limited.write_text(handoff.replace("--memory 2g --cpus 2","--memory 512m --cpus 1"))
 content=wrapper.read_text()
 assert content.count('source "$src/snapshot-handoff"')==1
 assert content.count("flags=(--read-only")==1
 wrapper.write_text(content.replace('source "$src/snapshot-handoff"', 'source "$ARC_FIXTURE_STAGE/limited-handoff"')
                    .replace("flags=(--read-only","flags=(--memory 512m --cpus 1 --pids-limit 128 --read-only"))
wrapper.chmod(0o700)
GEN
cd ..
python3 - <<'TEST'
import os,json,sqlite3,tempfile
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from arc_lab import launcher,token_usage,limit_policy,inference
from arc_lab.bounded_loop import digest
from arc_lab.role_profiles import selection
from arc_lab.codex_inference import SnapshotCodex
from campaigns.jev import worker_task,task_catalog,product_worker
st=Path(os.environ["ARC_FIXTURE_STAGE"])
import subprocess, shutil
repo=st/"synthetic"
(repo/"src").mkdir(parents=True)
(repo/"src/main.rs").write_text('type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;\nfn main()->Result<()>{\n    let p = std::env::args().nth(1).ok_or("missing")?;\n    std::fs::File::create(p)?;\n    println!(r#"{{"documents":0,"relations":0}}"#);\n    Ok(())\n}\n')
if os.environ["ARC_TEST_SCENARIO"]=="async":
 path=repo/"src/main.rs"; path.write_text("// Synthetic Rust fixture.\n"+"// padding\n"*10+path.read_text())
(repo/"Cargo.toml").write_text('[package]\nname="jev-engine"\nversion="0.1.0"\nedition="2021"\n')
(repo/"Cargo.lock").write_text('version = 4\n[[package]]\nname = "jev-engine"\nversion = "0.1.0"\n')
if os.environ.get("ARC_REVIEW_NONCE"):
 (repo/"tests").mkdir()
 (repo/"tests/operator_probe.rs").write_text(r'''#[test]
fn locked_binary_runs() {
    let result = std::process::Command::new(env!("CARGO_BIN_EXE_jev-engine"))
        .arg("/tmp/arc-review-test.db").output().unwrap();
    assert!(result.status.success());
    assert_eq!(std::str::from_utf8(&result.stdout).unwrap().trim(), r#"{"documents":0,"relations":0}"#);
    std::fs::write("/tmp/arc-review-tested", "locked_binary_runs").unwrap();
}
''')
def git(*args):
 return subprocess.check_output(["git","-C",repo,*args]).decode().strip()
git("init","-q");git("add",".");git("-c","user.name=Fixture","-c","user.email=fixture@localhost","commit","-qm","seed")
os.environ["ARC_JEV_PRODUCT_REPO"]=str(repo)
from campaigns.jev import commission
from arc_lab.accepted_tip import AcceptedTip
import contextlib, io, sys
parent = git("rev-parse","HEAD")
config=st/"roles.json"
config.write_text(json.dumps({"worker":{"model":"gpt-6-luna","effort":"low"}}))
with patch.object(launcher,"WRAPPER",st/"wrapper"),patch.object(commission,"brief",return_value="synthetic arity fixture"),patch.object(product_worker,"REV",parent),patch.object(product_worker,"vendor_files",return_value={}):
 if os.environ["ARC_TEST_SCENARIO"]=="async":
  from campaigns.jev.fixture_inference import Fixture
  from arc_lab.inference import Result, Usage
  from campaigns.jev.accepted_async import CATALOG
  class Planner(Fixture):
   def infer(self,req,record):
    menu=req.context["available"]; jobs=req.context["jobs"]; events=req.context["events"]
    choice=next((k for k in ("arity-primary","arity-alternative") if k in menu),None)
    if not choice and any(e["state"]=="conflict" for e in events):
     choice=next((k for k in ("resolve-arity","crate-lint") if k in menu),None)
    if not choice: choice="wait" if any(v["state"] in ("invoking","answered","evaluating") for v in jobs.values()) else "stop"
    return Result(dict(choice=choice,prediction="fixed synthetic test"),Usage(str(uuid4()),dict(input_tokens=3,output_tokens=1)),digest(choice.encode()))
  cfg=st/"policy"
  cfg.write_text(json.dumps(dict(version=1,workers=2,planner_calls=8,mastermind_exposure=8,worker_exposure=64,
                                 dependencies={k:[] for k in CATALOG})))
  argv=["commission",str(st),str(st/"run"),"--mastermind-backend","fixture","--worker-backend","codex-snapshot","--worker-only","--accepted-source",str(st/"accepted"),"--token-limit","1000","--role-config",str(config),"--async-policy",str(cfg),"--async-policy-sha256",digest(cfg.read_bytes())]
  with patch.dict(commission.BACKENDS,fixture=Planner),patch.object(sys,"argv",argv),contextlib.redirect_stdout(io.StringIO()) as out:
   commission.main()
  report=json.loads(out.getvalue())
  print("async phases",{k:v["state"] for k,v in report["jobs"].items()},report["state"],flush=True)
  before_usage=report["codex_usage"]
  with patch.dict(commission.BACKENDS,fixture=Planner),patch.object(sys,"argv",argv),contextlib.redirect_stdout(io.StringIO()) as replay:
   commission.main()
  assert json.loads(replay.getvalue())["codex_usage"]==before_usage
  events=report["events"]; assert len(events)==4, [(e["task"],e["state"],e.get("reason")) for e in events]
  assert sorted(e["state"] for e in events)==["conflict","passed","passed","passed"]
  by={e["task"]:e for e in events}
  assert by["arity-primary"]["base"]==by["arity-alternative"]["base"]==parent
  assert by["crate-lint"]["base"]==by["resolve-arity"]["base"]
  assert any(by[k]["parent"]!=by[k]["base"] for k in ("crate-lint","resolve-arity"))
  store=AcceptedTip(st/"accepted"/report["campaign_id"],repo,parent)
  final=store.git("show",store.tip()+":src/main.rs").decode()
  assert final.startswith("#![forbid(unsafe_code)]") and 'Err("resolve-arity".into())' in final
  for v in report["jobs"].values():
   root=Path.home()/".local/state/arc-snapshot-v1"/v["job_id"]
   if root.exists(): shutil.rmtree(root)
  print("PASS concurrent pairs, retained conflict, planner resolution and independently graded combined tip",flush=True)
  sys.exit(0)
 for idx in range(2):
  os.environ["ARC_FIXTURE_PARENT"]=parent
  state=st/str(idx)
  argv=["commission",str(st),str(state),"--mastermind-backend","fixture","--worker-backend","codex-snapshot","--enable-worker-task","jev-cli-arity","--worker-only","--accepted-source",str(st/"accepted"),"--token-limit","500","--role-config",str(config)]
  task="jev-cli-arity"
  if os.environ["ARC_TEST_SCENARIO"]=="catalog":
   from campaigns.jev import task_catalog
   task="job-cli-arity"
   spec=dict(id=task,objective=task_catalog.ARITY_OBJECTIVE,repository="scrungus/jev-engine",revision=product_worker.REV,allowed_paths=[product_worker.PATH],evaluator=task_catalog.ARITY,evaluator_sha256=task_catalog.PINS["product_worker.py"])
   manifest=st/"catalog.json"
   manifest.write_text(json.dumps(dict(version=1,tasks=[spec])))
   at=argv.index("--enable-worker-task")
   argv[at:at+2]=["--worker-catalog",str(manifest),"--worker-catalog-sha256",digest(manifest.read_bytes())]
  journal=state/("delegated-"+task)/"worker.jsonl"
  try:
   with patch.object(sys,"argv",argv),contextlib.redirect_stdout(io.StringIO()):
    commission.main()
   rows=list(map(json.loads,journal.read_text().splitlines()))
   art=rows[-1]["artifact"]
   assert art["verdict"]=="passed" and art["base"]==parent
   with sqlite3.connect(st/"codex-campaign.sqlite3") as meter:
    campaign,_=token_usage.campaign_scope(meter,None)
    store=AcceptedTip(st/"accepted"/campaign,repo,git("rev-parse","HEAD"))
    assert store.db.execute("SELECT count(*) FROM jobs WHERE state='accepted' AND receipt IS NOT NULL").fetchone()[0]==idx+1
    assert meter.execute("SELECT count(*) FROM codex_roles WHERE role='worker'").fetchone()[0]==idx+1
    if idx==1 and os.environ.get("ARC_REVIEW_NONCE"):
     revision=store.db.execute("SELECT revision FROM job_environments WHERE job=(SELECT id FROM jobs WHERE candidate=?)",(art["candidate"],)).fetchone()[0]
     checkout={name:store.git("cat-file","blob",oid) for name,(_,oid) in store.files(art["candidate"]).items()}
     check_script="""set -eu
cd /tmp
tar xf -
cd src
export HOME=/tmp CARGO_HOME=/tmp/cargo
cargo build --offline --locked -q
cargo test --offline --locked --test operator_probe -- --exact locked_binary_runs >&2
test "$(cat /tmp/arc-review-tested)" = locked_binary_runs
printf '%s' verified
"""
     assert product_worker.check(checkout,{},script=check_script)=="verified"
     print("ARC_SMOKE "+json.dumps(dict(revision=revision,nonce=os.environ["ARC_REVIEW_NONCE"],
         accepted_commit=art["candidate"],evaluation=art["receipt"],locked_build=True,executed_test="operator_probe::locked_binary_runs",rust_image=product_worker.IMAGE)))
    parent=art["candidate"]
    assert parent==store.tip() and art["parent"]==art["base"]
    print("PASS commission planner selection, pinned CLI edit, cargo check, independent grade, parent",idx+1,"fixture tokens",token_usage.summary(meter)["known_tokens"])
  finally:
   if journal.exists():
    op=json.loads(journal.read_text().splitlines()[0])["operation"]
    operation_root=Path.home()/".local/state/arc-snapshot-v1"/op
    if operation_root.exists(): shutil.rmtree(operation_root)
TEST
