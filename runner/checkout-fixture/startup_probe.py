"""Render a credential-free one-shot startup diagnostic on the original cached images."""
import json
from pathlib import Path
import sys

from render import render

HERE = Path(__file__).resolve().parent
BINARY_SHA256 = "8b076290181b6efe15ea026d25ce6355a4f299f7a2c36d856f1e7a7ec7fd9064"
OLD = "localhost/arc-fixture-cli@sha256:a7212f2085672b15cb34b78724721d521b519f3b0e59aa15469f8755f42783af"
# Only a fixed final message can be returned. No inference or tool invocation.
PEER = """import json
from http.server import BaseHTTPRequestHandler,HTTPServer
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def do_POST(self):
        n=int(self.headers.get('Content-Length',0))
        if self.path!='/v1/responses' or not 0<n<=1000000 or self.server.used:
            self.send_error(400);return
        print('{"loopback_headers":true}',flush=True)
        self.server.used=True
        self.rfile.read(n)
        item=dict(type='message',id='m',role='assistant',content=[dict(type='output_text',text='done')])
        r=dict(id='r',status='completed',output=[item],usage=dict(input_tokens=1,output_tokens=1,total_tokens=2))
        events=[dict(type='response.created',response={'id':'r'}),dict(type='response.output_item.done',item=item,output_index=0),dict(type='response.completed',response=r)]
        wire=''.join('data: '+json.dumps(e)+'\\n\\n' for e in events).encode()
        self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(wire)));self.end_headers();self.wfile.write(wire)
        print('{"loopback_request":true}',flush=True)
s=HTTPServer(('127.0.0.1',8787),Handler);s.used=False;s.serve_forever()
"""


def job(operation):
    result=render(operation)
    result["metadata"]["name"]="arc-startup-"+operation
    spec=result["spec"]["template"]["spec"]
    seed,issuer,checker,worker=spec["initContainers"]
    # Fixed compiler inputs only; no worker-controlled source enters this build.
    source=(HERE/"startup-probe.c").read_text()
    checker["args"][0]="cc -x c -static -Os -o /arc-check/startup-probe - <<'END_C'\n"+source+"END_C\n"+"echo '"+BINARY_SHA256+"  /arc-check/startup-probe' | sha256sum -cs\n"+checker["args"][0]
    issuer.update(command=["python","-I","-B","-c"],args=[PEER])
    worker.update(image=OLD,command=["/arc-check/startup-probe"])
    marker=spec["containers"][0]
    marker.update(command=["python","-I","-B","-c"],args=["print('startup probe completed')"])
    marker.pop("volumeMounts")
    return result


if __name__=="__main__":
    print(json.dumps(job(sys.argv[1]),indent=2))
