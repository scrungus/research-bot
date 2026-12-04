"""Render the restricted, credential-free Rust checkout acceptance on cached pins."""
from copy import deepcopy
import json
import sys
from render import HERE, render

PROXY_SHA = "280418bdde2f221a99e4afc75cd2588bd2339ab68c20f16b2f45dc99c383d6ce"


def job(operation):
    manifest = render(operation, pins_file=HERE/"scoped-images.json")
    spec = manifest["spec"]["template"]["spec"]
    _, issuer, checker, worker = spec["initContainers"]
    program = (HERE/"scoped_edit.py").read_text()
    # The independent collector comes from the pinned control image.
    program = "import sys\nsys.path.insert(0,'/fixture')\n" + program + """
import fixture, threading
def tool(old,new):
    name = 'break_fixture' if old == SEED['src/main.rs'] else 'repair_fixture'
    return 'text(await tools.mcp__editor__'+name+'({}))'
fixture.edit=tool
threading.Thread(target=serve,daemon=True).start()
fixture.main()
"""
    issuer.update(command=["python","-I","-B","-c"],args=[program,"issuer"],
                  volumeMounts=[dict(name="work",mountPath="/candidate.rs",subPath="snapshot/src/main.rs")])
    source = (HERE/"edit-stdio.c").read_text()
    checker["args"][0] = ("cc -x c -static -Os -o /arc-check/edit-stdio - <<'END_C'\n"
        +source+"END_C\necho '"+PROXY_SHA+"  /arc-check/edit-stdio' | sha256sum -cs\n"+checker["args"][0])
    for mount in worker["volumeMounts"]:
        if mount["name"] == "work":
            mount["readOnly"] = True
    flags = worker["args"]
    i = flags.index("exec")
    for setting in ('mcp_servers.editor.command="/arc-check/edit-stdio"','mcp_servers.editor.required=true',
                    'mcp_servers.editor.enabled_tools=["break_fixture","repair_fixture"]',
                    'mcp_servers.editor.tools.break_fixture.approval_mode="approve"',
                    'mcp_servers.editor.tools.repair_fixture.approval_mode="approve"'):
        flags[i:i] = ["-c",setting]
    grade = deepcopy(checker)
    for key in ("restartPolicy","startupProbe"):
        del grade[key]
    grade.update(name="build", args=["rustc /work/snapshot/src/main.rs -o /tmp/arc-fixed-grade && /tmp/arc-fixed-grade"])
    grade["volumeMounts"]=[m for m in grade["volumeMounts"] if m["name"]!="ipc"]
    spec["initContainers"].append(grade)
    return manifest


if __name__ == "__main__":
    print(json.dumps(job(sys.argv[1]),indent=2))
