"""Review only. No API calls, provider credentials or mutable image selection."""
import json
from pathlib import Path
import sys
from uuid import UUID
from rehearse import PYTHON

def render(operation):
    if str(UUID(operation))!=operation: raise ValueError("canonical UUID required")
    limits={"cpu":"500m","memory":"384Mi","ephemeral-storage":"32Mi"}
    worker=dict(name="worker",image=PYTHON,imagePullPolicy="Never",stdin=True,stdinOnce=True,tty=False,
                command=["python","-I","-B","-c",Path(__file__).with_name("worker.py").read_text()],
                args=[operation],securityContext=dict(allowPrivilegeEscalation=False,readOnlyRootFilesystem=True,
                capabilities=dict(drop=["ALL"])),resources=dict(limits=limits,requests=limits),
                volumeMounts=[dict(name="checkout",mountPath="/work")])
    spec=dict(serviceAccountName="arc-workload",automountServiceAccountToken=False,enableServiceLinks=False,
              restartPolicy="Never",securityContext=dict(runAsNonRoot=True,runAsUser=65532,runAsGroup=65532,
              fsGroup=65532,seccompProfile=dict(type="RuntimeDefault")),containers=[worker],
              volumes=[dict(name="checkout",emptyDir=dict(sizeLimit="16Mi"))])
    return dict(apiVersion="batch/v1",kind="Job",metadata=dict(namespace="arc",name="arc-split-"+operation),
                spec=dict(completions=1,parallelism=1,backoffLimit=0,activeDeadlineSeconds=65,
                          ttlSecondsAfterFinished=3600,template=dict(spec=spec)))
if __name__=="__main__":print(json.dumps(render(sys.argv[1]),indent=2))
