"""Render only the credential-free fixture; do not submit Jobs."""
import argparse
import hashlib
import json
from pathlib import Path
from uuid import UUID

from fixture import SEED

HERE=Path(__file__).parent
RUST="docker.io/library/rust@sha256:45c1c35cd364b8055e9e86f8ecd3e8c874b2dcb658d8a4f94b5d111aa0d651a2"
def sha(b): return hashlib.sha256(b).hexdigest()

def render(operation, *, pins_file=HERE/"images.json"):
    if str(UUID(operation)) != operation: raise ValueError("canonical UUID required")
    pins=json.loads(pins_file.read_text())
    cli=pins["cli"]; control=pins["control"]
    binding=dict(operation=operation,revision=pins["fixture_git"],environment=sha(pins_file.read_bytes()),
                 path="src/main.rs",base_sha256=sha(SEED["src/main.rs"].encode()))
    volumes={"work":("16Mi","/work"),"ipc":("16Mi","/arc-check"),"profile":("16Mi","/profile"),"tmp":("128Mi","/tmp"),"worker-tmp":("16Mi","/tmp")}
    def c(name,image,command,args,cpu,mem,mounts):
        return dict(name=name,image=image,imagePullPolicy="Never",command=command,args=args,
                    resources=dict(requests={"cpu":cpu,"memory":mem,"ephemeral-storage":"32Mi"},
                                   limits={"cpu":cpu,"memory":mem,"ephemeral-storage":"160Mi"}),
                    securityContext=dict(runAsNonRoot=True,runAsUser=65532,runAsGroup=65532,readOnlyRootFilesystem=True,
                        allowPrivilegeEscalation=False,capabilities=dict(drop=["ALL"])),
                    volumeMounts=[dict(name=v,mountPath=volumes[v][1],**({"readOnly":True} if ro else {})) for v,ro in mounts])
    python=["python","-I","-B","/fixture/fixture.py"]
    seed=c("seed",control,python,["seed"],"250m","128Mi",[("work",False),("ipc",False)])
    issuer=c("issuer",control,python,["issuer"],"150m","64Mi",[])
    del issuer["volumeMounts"]
    issuer.update(restartPolicy="Always",startupProbe=dict(exec=dict(command=["python","-I","-c",
        "import socket; socket.create_connection(('127.0.0.1',8787),1).close()"]),periodSeconds=1,failureThreshold=15))
    checker=c("checker",RUST,["sh","-ec"],["mkdir -p /tmp/vendor; exec /arc-check/cargo-feedback serve"],"850m","448Mi",
              [("work",True),("ipc",False),("tmp",False)])
    checker.update(restartPolicy="Always",env=[dict(name=k,value=v) for k,v in
            dict(HOME="/tmp",CARGO_HOME="/tmp/cargo",CARGO_TARGET_DIR="/tmp/target",CARGO_NET_OFFLINE="true").items()],
            startupProbe=dict(exec=dict(command=["test","-S","/arc-check/check.sock"]),periodSeconds=1,failureThreshold=15))
    flags=["-a","never"]
    for feature in ("shell_tool","plugins","multi_agent","multi_agent_v2","view_image"):
        flags.extend(["--disable",feature])
    # This fixed synthetic snapshot has no project instruction files.
    for option in ('project_doc_max_bytes=0','web_search="disabled"','permissions.arc.extends=":read-only"',
                   'permissions.arc.filesystem={"/profile"="deny","/work/snapshot"="write"}','default_permissions="arc"',
                   'mcp_servers.arc.command="/arc-check/cargo-feedback"','mcp_servers.arc.enabled_tools=["cargo_check"]',
                   'mcp_servers.arc.tools.cargo_check.approval_mode="approve"','mcp_servers.arc.tools.cargo_check.output_token_limit=128',
                   'mcp_servers.arc.required=true','model_provider="fixture"','model_providers.fixture.name="fixture"',
                   'model_providers.fixture.base_url="http://127.0.0.1:8787/v1"','model_providers.fixture.wire_api="responses"'):
        flags.extend(["-c",option])
    flags.extend(["exec","--json","--ephemeral","--ignore-rules","--ignore-user-config","--skip-git-repo-check",
                  "Complete the fixed synthetic Rust edit. Use the registered cargo_check before correcting it."])
    worker=c("worker",cli,["/bin/arc-supervise"],flags,"1","512Mi",[("work",False),("profile",False),("ipc",True),("worker-tmp",False)])
    worker["env"]=[dict(name="ARC_OPERATION",value=operation),dict(name="ARC_POD_UID",valueFrom=dict(fieldRef=dict(fieldPath="metadata.uid")))]
    worker["workingDir"]="/work"
    collector=c("collector",control,python,["collect",json.dumps(binding,sort_keys=True)],"250m","128Mi",[("work",True)])
    spec=dict(restartPolicy="Never",serviceAccountName="arc-workload",automountServiceAccountToken=False,enableServiceLinks=False,
              securityContext=dict(runAsNonRoot=True,runAsUser=65532,runAsGroup=65532,fsGroup=65532,seccompProfile=dict(type="RuntimeDefault")),
              initContainers=[seed,issuer,checker,worker],containers=[collector],
              volumes=[dict(name=v,emptyDir=dict(sizeLimit=size)) for v,(size,_) in volumes.items()])
    return dict(apiVersion="batch/v1",kind="Job",metadata=dict(name="arc-checkout-"+operation,namespace="arc"),
                spec=dict(completions=1,parallelism=1,backoffLimit=0,activeDeadlineSeconds=180,ttlSecondsAfterFinished=3600,
                          template=dict(spec=spec)))

if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("operation")
    print(json.dumps(render(parser.parse_args().operation),indent=2))
