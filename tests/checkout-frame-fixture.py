"""Exercise the collector wire format with the real stopped CLI workspace, offline."""
import json
import os
from pathlib import Path
import sys
from arc_lab import checkout_handoff, tree_artifact
from campaigns.jev.accepted_arity import profiles

root=Path(sys.argv[1])
before=(root/"tree.tar").read_bytes()
path=(root/"tree-path").read_text()
source=tree_artifact.inspect(before)[path][1]
bound=checkout_handoff.binding(root.name,os.environ["ARC_FIXTURE_PARENT"],profiles()[1],path,source)
frame=checkout_handoff.pack(bound,before,(root/"tree.after").read_bytes())
candidate=checkout_handoff.receive(frame,bound,source)
if candidate["source"].encode() != (root/"artifact.partial").read_bytes():
    raise ValueError("candidate transfer mismatch")
receipt=json.loads((root/"exit.json").read_bytes())
if receipt["code"] != 0 or not receipt["receipt"] or not receipt["counters"]:
    raise ValueError("missing CLI terminal or usage")
print("PASS stopped workspace and separately attributed fixture receipt",file=sys.stderr)
