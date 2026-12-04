"""No-argument, fixed-transition MCP editor for the public Rust fixture only."""
import json
import os
import stat
from socketserver import StreamRequestHandler, TCPServer

from fixture import BROKEN, FINAL, SEED

TARGET = "/candidate.rs"
STEPS = {"break_fixture": (SEED["src/main.rs"], BROKEN), "repair_fixture": (BROKEN, FINAL)}


def edit(fd, name, arguments):
    if name not in STEPS or arguments != {}:
        raise ValueError("invalid action")
    before, after = (s.encode() for s in STEPS[name])
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or os.pread(fd, 256, 0) != before:
        raise ValueError("wrong candidate")
    if os.pwrite(fd, after, 0) != len(after):
        raise OSError("incomplete write")
    os.ftruncate(fd, len(after))
    return {"content": [{"type": "text", "text": "edited"}]}


def exchange(fd, req):
    method = req["method"]
    if "id" not in req:
        return None
    reply = {"jsonrpc": "2.0", "id": req["id"]}
    params = req.get("params", {})
    if method == "initialize":
        result = dict(protocolVersion=params["protocolVersion"], capabilities={"tools": {}},
                      serverInfo={"name": "arc-synthetic-edit", "version": "1"})
    elif method == "tools/list":
        result = {"tools": [dict(name=name, description="Fixed synthetic transition",
                            inputSchema={"type":"object","properties":{},"additionalProperties":False})
                            for name in STEPS]}
    elif method == "ping":
        result = {}
    elif method == "tools/call":
        try:
            result = edit(fd, params["name"], params.get("arguments", {}))
        except (KeyError, ValueError):
            reply["error"] = {"code": -32602, "message": "refused fixture edit"}
            return reply
    else:
        reply["error"] = {"code": -32601, "message": "unregistered method"}
        return reply
    reply["result"] = result
    return reply


def serve():
    # Kubernetes mounts only the seeded regular file at a fixed root-level path.
    fd = os.open(TARGET, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    class Handler(StreamRequestHandler):
        def handle(self):
            self.request.settimeout(45)
            for _ in range(32):
                line = self.rfile.readline(8193)
                if not line or len(line) > 8192 or not line.endswith(b"\n"):
                    return
                reply = exchange(fd, json.loads(line))
                data = json.dumps(reply).encode() if reply is not None else b""
                self.wfile.write(data + b"\n")
    with TCPServer(("127.0.0.1", 8788), Handler) as server:
        server.serve_forever()
