"""Fixed four-turn local issuer, seed and independent stopped-tree collector."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
import base64

SEED = {
    "Cargo.toml": '[package]\nname="arc-fixture"\nversion="0.1.0"\nedition="2021"\n',
    "Cargo.lock": 'version = 4\n\n[[package]]\nname = "arc-fixture"\nversion = "0.1.0"\n',
    "src/main.rs": 'fn main() { let x: u32 = 1; assert_eq!(x, 1); }\n',
}
TREE=Path("/work/snapshot")
FINAL=SEED["src/main.rs"].replace("= 1;", "= 2;").replace("x, 1","x, 2")
BROKEN=SEED["src/main.rs"].replace("= 1;", "= true;")
def sha(b): return hashlib.sha256(b).hexdigest()
def edit(old,new):
    patch="*** Begin Patch\n*** Update File: snapshot/src/main.rs\n@@\n-"+old.strip()+"\n+"+new.strip()+"\n*** End Patch"
    return "text(await tools.apply_patch("+json.dumps(patch)+"))"

class Issuer(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def do_POST(self):
        n=int(self.headers.get("Content-Length",0))
        if self.path!="/v1/responses" or not 0<n<=1000000 or self.server.turn>=4:
            self.send_error(400); return
        request=self.rfile.read(n)
        i=self.server.turn
        if i==2 and b"E0308" not in request:
            self.send_error(409); return
        calls=[edit(SEED["src/main.rs"],BROKEN),"text(await tools.mcp__arc__cargo_check({}))",edit(BROKEN,FINAL)]
        item=(dict(type="custom_tool_call",namespace="functions",name="exec",id="c"+str(i),call_id="call_"+str(i),input=calls[i])
              if i<3 else dict(type="message",id="m",role="assistant",content=[dict(type="output_text",text="done")]))
        r=dict(id="resp"+str(i),status="completed",output=[item],usage=dict(input_tokens=10,output_tokens=2,total_tokens=12))
        events=[dict(type="response.created",response={"id":r["id"]}),dict(type="response.output_item.done",item=item,output_index=0),dict(type="response.completed",response=r)]
        body="".join("data: "+json.dumps(e)+"\n\n" for e in events).encode()
        self.server.turn+=1
        self.send_response(200); self.send_header("Content-Type","text/event-stream"); self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body)
        if i==3:
            print(json.dumps(dict(fixture=True,responses=4,input_tokens=40,output_tokens=8,diagnostic="E0308")),flush=True)

def main():
    mode=sys.argv[1]
    if mode=="issuer":
        server=HTTPServer(("127.0.0.1",8787),Issuer)
        server.turn=0
        server.serve_forever()
    elif mode=="seed":
        for name,value in SEED.items():
            p=TREE/name; p.parent.mkdir(exist_ok=True,parents=True); p.write_text(value); p.chmod(0o644)
        shutil.copyfile("/fixture/cargo-feedback","/arc-check/cargo-feedback"); os.chmod("/arc-check/cargo-feedback",0o555)
    elif mode=="collect":
        import stat
        if set(p.name for p in TREE.parent.iterdir())!={"snapshot"} or TREE.is_symlink(): raise ValueError("unexpected workspace")
        def inventory(d,names):
            with os.scandir(d) as entries:
                for e in entries:
                    if e.name not in names: raise ValueError("unapproved file")
                    names.remove(e.name)
            if names: raise ValueError("missing entry")
        inventory(TREE,{"Cargo.toml","Cargo.lock","src"})
        if not stat.S_ISDIR((TREE/"src").lstat().st_mode): raise ValueError("unexpected source directory")
        inventory(TREE/"src",{"main.rs"})
        for name,original in SEED.items():
            p=TREE/name; st=p.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_size>32768 or st.st_mode&0o7111: raise ValueError("unsafe entry")
            b=p.read_bytes()
            if b!=(FINAL if name=="src/main.rs" else original).encode(): raise ValueError("unexpected fixture result")
        b=FINAL.encode()
        print(json.dumps(dict(version=1,binding=json.loads(sys.argv[2]),sha256=sha(b),source_b64=base64.b64encode(b).decode())))
    else: raise ValueError("unknown fixture role")
if __name__=="__main__": main()
