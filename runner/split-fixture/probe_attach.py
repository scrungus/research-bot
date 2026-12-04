"""Capture client request metadata on loopback; never upgrade or open a stream."""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import parse_qs,urlsplit

NAME="arc-synthetic-pod"

class Endpoint(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def handle_request(self):
        url=urlsplit(self.path)
        path=url.path
        code=200
        if path=="/api":
            obj=dict(kind="APIVersions",apiVersion="v1",versions=["v1"],serverAddressByClientCIDRs=[])
        elif path=="/apis":
            obj=dict(kind="APIGroupList",apiVersion="v1",groups=[])
        elif path=="/api/v1":
            obj=dict(kind="APIResourceList",apiVersion="v1",groupVersion="v1",resources=[dict(name="pods",singularName="pod",namespaced=True,kind="Pod",verbs=["get"])])
        elif path==f"/api/v1/namespaces/arc/pods/{NAME}":
            obj=dict(kind="Pod",apiVersion="v1",metadata=dict(name=NAME,namespace="arc",uid="synthetic-uid"),spec=dict(containers=[dict(name="worker",image="unused",stdin=True)]),status=dict(phase="Running"))
        else:
            self.server.seen.append((self.command,path,parse_qs(url.query),self.headers.get("Upgrade","")))
            code=403
            obj=dict(kind="Status",apiVersion="v1",status="Failure",reason="Forbidden",message="fixture capture complete",code=403)
        raw=json.dumps(obj).encode()
        self.send_response(code);self.send_header("Content-Type","application/json");self.send_header("Content-Length",str(len(raw)));self.end_headers();self.wfile.write(raw)
    do_GET=do_POST=handle_request

def main():
    kubectl=shutil.which("kubectl")
    with TemporaryDirectory() as home, ThreadingHTTPServer(("127.0.0.1",0),Endpoint) as server:
        thread=Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            for mode in ("default","false"):
                server.seen=[]
                # Use an explicit kubeconfig with no users, credentials or external endpoints.
                base="http://127.0.0.1:"+str(server.server_port)
                config=Path(home)/"fixture.json"
                config.write_text(json.dumps(dict(apiVersion="v1",kind="Config",clusters=[dict(name="fixture",cluster={"server":base})],contexts=[dict(name="fixture",context={"cluster":"fixture"})],**{"current-context":"fixture"})))
                env=dict(PATH=os.environ["PATH"],HOME=home,KUBECONFIG=str(config))
                if mode!="default":env["KUBECTL_REMOTE_COMMAND_WEBSOCKETS"]=mode
                proc=subprocess.run([kubectl,"--kubeconfig",str(config),"--server",base,"-n","arc","attach",NAME,"-c","worker","-i"],input=b"",capture_output=True,timeout=8,env=env)
                assert proc.returncode!=0
                attaches=[r for r in server.seen if r[1].endswith("/attach")]
                assert attaches,(server.seen,proc.stderr[-250:])
                method,path,query,upgrade=attaches[0]
                assert path==f"/api/v1/namespaces/arc/pods/{NAME}/attach" and query.get("container")==["worker"]
                assert query.get("stdin")==query.get("stdout")==["true"] and query.get("tty",["false"])==["false"]
                print(json.dumps(dict(mode=mode,attempts=attaches)))
        finally: server.shutdown();thread.join()
if __name__=="__main__": main()
