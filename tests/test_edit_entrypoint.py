"""Run actual CLI handlers, fixed container command and credential-free loopback API."""
import contextlib
import io
import json
import os
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from arc_lab import cli, patch_executor as worker


class Entry(unittest.TestCase):
    def test_both_selected_environments(self):
        class API(BaseHTTPRequestHandler):
            def log_message(self,*args): pass

            def dispatch(self):
                server = self.server
                payload = self.rfile.read(int(self.headers.get("Content-Length","0")))
                value = json.loads(payload) if payload else {}
                code = 200
                if self.path.endswith("selfsubjectreviews"):
                    result = dict(status=dict(userInfo=dict(username=worker.CONTROLLER)))
                    code=201
                elif self.command=="POST" and self.path==worker.JOBS:
                    container = value["spec"]["template"]["spec"]["containers"][0]
                    assert container["image"] == worker.IMAGE
                    server.artifact = json.loads(subprocess.check_output(container["command"] + container["args"],timeout=4))
                    server.jobname = value["metadata"]["name"]
                    server.creates += 1
                    result = dict(metadata=dict(uid="fixture-job"))
                    code=201
                elif self.command=="DELETE":
                    assert value["preconditions"]["uid"] == "fixture-job"
                    server.deletes += 1
                    result={}
                elif self.path.startswith(worker.JOBS) and server.deletes:
                    code,result=404,None
                elif self.path.startswith(worker.JOBS):
                    result=dict(metadata=dict(uid="fixture-job"),status=dict(conditions=[dict(type="Complete",status="True")]))
                elif "labelSelector" in self.path:
                    result=dict(items=[dict(metadata=dict(name=server.jobname+"-abc",ownerReferences=[dict(uid="fixture-job",controller=True)]))])
                elif "metrics.k8s.io" in self.path:
                    code,result=403,{}
                elif "/log?" in self.path:
                    result=server.artifact
                else: raise AssertionError(self.path)
                self.send_response(code)
                self.end_headers()
                self.wfile.write(json.dumps(result).encode())

            do_GET=do_POST=do_DELETE=dispatch

        with tempfile.TemporaryDirectory() as temp, HTTPServer(("127.0.0.1",0),API) as server:
            server.creates=server.deletes=0
            thread=threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()
            def request(method,path,body=None,expected=200):
                conn=HTTPConnection(*server.server_address,timeout=5)
                try:
                    conn.request(method,path,json.dumps(body) if body else None)
                    res=conn.getresponse()
                    if res.status not in ((expected,) if isinstance(expected,int) else expected):
                        raise RuntimeError("fixture status "+str(res.status))
                    return json.loads(res.read())
                finally: conn.close()
            binary=Path(temp)/"podman"
            binary.write_text("""#!/usr/bin/env python3
import os,sys
if sys.argv[1]=='info': print('true')
elif sys.argv[1]=='image': sys.exit(0)
else:
 assert sys.argv[1]=='run' and '--network=none' in sys.argv and '--read-only' in sys.argv
 args=sys.argv[sys.argv.index('python'):]
 os.execvp(args[0],args)
""")
            binary.chmod(0o700)
            def invoke(home,*args):
                with patch.object(sys,"argv",["arc","--home",str(home),*args]), contextlib.redirect_stdout(io.StringIO()) as out:
                    cli.main()
                return json.loads(out.getvalue())
            try:
                with patch.dict(os.environ,PATH=temp+":"+os.environ["PATH"]), patch.object(worker,"api",request), patch.object(worker,"preflight",side_effect=lambda:request("POST","/apis/authentication.k8s.io/v1/selfsubjectreviews",expected=201)):
                    for engine in ("podman","k3s"):
                        home=Path(temp)/engine
                        if engine=="podman": home=Path(temp)/"local"
                        setup=invoke(home,"setup","scoped-edit-cpu","--executor",engine,"--jobs","1")
                        result=invoke(home,"job","fixture","scoped-edit-cpu",setup["evaluator"])
                        self.assertEqual((result["executor"],result["verdict"]),(engine,"passed"))
                        with self.assertRaises(SystemExit): invoke(home,"job","second","scoped-edit-cpu",setup["evaluator"])
                    self.assertEqual((server.creates,server.deletes),(1,1))
            finally:
                server.shutdown()
                thread.join()
