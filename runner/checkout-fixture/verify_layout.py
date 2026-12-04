"""Verify all reachable OCI blobs before staging. Never extract image files."""
import hashlib
import json
from pathlib import Path
import re
import sys
import tarfile


def verify(directory, role, expected):
    root=directory/role
    seen=set()
    def blob(desc):
        digest=desc["digest"]
        if not re.fullmatch("sha256:[0-9a-f]{64}",digest): raise ValueError("invalid blob digest")
        file=root/"blobs"/"sha256"/digest[7:]
        h=hashlib.sha256()
        with file.open("rb") as stream:
            while chunk:=stream.read(1<<20): h.update(chunk)
        if file.stat().st_size!=desc["size"] or h.hexdigest()!=digest[7:]: raise ValueError("corrupt blob")
        seen.add(file.name)
        return file
    manifest,=json.loads((root/"index.json").read_bytes())["manifests"]
    if manifest["digest"]!=expected: raise ValueError("manifest differs from approved pin")
    data=json.loads(blob(manifest).read_bytes())
    config=json.loads(blob(data["config"]).read_bytes())
    if (config["os"],config["architecture"])!=("linux","amd64"): raise ValueError("wrong platform")
    layers=[blob(layer) for layer in data["layers"]]
    if set(p.name for p in (root/"blobs"/"sha256").iterdir())!=seen: raise ValueError("unexpected blobs")
    # For the derived controller, verify the fixture layer only; its Python
    # base has a separate immutable upstream pin. The CLI starts from scratch.
    names={}
    for layer in layers if role=="cli" else layers[-1:]:
        with tarfile.open(layer,"r:*") as archive:
            for member in archive:
                if member.isfile():
                    h=hashlib.sha256()
                    with archive.extractfile(member) as src:
                        while chunk:=src.read(1<<20): h.update(chunk)
                    names[member.name.removeprefix("./")]=h.hexdigest()
    return dict(manifest=expected,config=data["config"]["digest"],files=names)


if __name__=="__main__":
    root=Path(sys.argv[1])
    pins=json.loads(Path(__file__).with_name("images.json").read_bytes())
    detail={role:verify(root,role,pins[role].split("@")[1]) for role in ("cli","control")}
    if detail!=json.loads(Path(__file__).with_name("provenance.json").read_bytes()):
        raise ValueError("layout differs from reviewed file roster")
    print(json.dumps(detail,sort_keys=True,indent=2))
