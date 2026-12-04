import argparse
import html
import json
import os
import time
import zipfile
import secrets
import hmac
from urllib.parse import parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .core import Lab, METHODS, pack
from .summary import markdown
from .doctor import inspect


def export(lab, c, path):
    r = lab.report(c)
    with zipfile.ZipFile(path, "x", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("report.json", pack(r))
        z.writestr("REPORT.md", markdown(r))
        z.write(Path(__file__).with_name("replay.py"), "replay.py")
        z.writestr("brief.md", lab.read(r["brief"]))
        z.writestr("evaluator.py", lab.read(r["manifest"]["evaluator"]))
        for v, body in lab.db.execute("SELECT v,body FROM manifests WHERE c=?", (c,)):
            z.writestr(f"manifests/{v}.json", body)
        z.writestr(
            "REPLAY.txt",
            "For each evidence JSON: pipe its plan object as JSON into python3 -I evaluator.py. Compare errors, cases and inspections, not elapsed_ns. For confirmation, substitute the saved confirmation seeds.\n",
        )
        for key in r["evidence"]:
            z.writestr("evidence/" + key + ".json", lab.read(key))
    return str(path)


def render(lab, c, token=None):
    from urllib.parse import quote

    if c:
        r = lab.report(c)
        sections = [
            ("Contract", r["manifest"]),
            ("State", {k: r[k] for k in ("state", "approved", "incumbent")}),
            ("Usage", r["usage"]),
            ("Experiments", r["jobs"]),
            ("Timeline", r["timeline"]),
            ("Evidence", r["evidence"]),
        ]
        content = "".join(
            "<h2>"
            + title
            + "</h2><pre>"
            + html.escape(json.dumps(data, indent=2))
            + "</pre>"
            for title, data in sections
        )
        if token:
            buttons = "".join(
                f'<button name="action" value="{v}">{v}</button>'
                for v in ("pause", "resume", "stop")
            )
            content += f'<form method="post"><input type="hidden" name="csrf" value="{token}">{buttons}</form>'
    else:
        content = "".join(
            f'<p><a href="/{quote(row[0])}">{html.escape(lab.manifest(row[0])["question"])}</a> · {html.escape(row[1])}</p>'
            for row in lab.db.execute("SELECT id,state FROM campaigns")
        )
    return (
        "<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=10><title>ARC Lab</title>"
        "<style>body{max-width:70rem;margin:3rem auto;padding:1rem;font:16px system-ui}pre{white-space:pre-wrap;overflow-wrap:anywhere}</style>"
        '<h1><a href="/">ARC campaigns</a></h1>' + content
    ).encode()


def serve(lab, port):
    token = secrets.token_hex(32)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.headers.get("Origin") not in {
                f"http://127.0.0.1:{port}",
                f"http://localhost:{port}",
            } or self.headers.get("Host") not in {
                f"127.0.0.1:{port}",
                f"localhost:{port}",
            }:
                self.send_error(403)
                return
            self.connection.settimeout(3)
            try:
                size = int(self.headers.get("Content-Length", "-1"))
                if not 0 < size <= 1024:
                    raise ValueError("invalid request")
                form = parse_qs(self.rfile.read(size).decode(), strict_parsing=True)
                if not hmac.compare_digest(form.get("csrf", [""])[0], token):
                    self.send_error(403)
                    return
                action = form["action"][0]
                if action not in ("pause", "resume", "stop"):
                    raise ValueError("unsupported action")
                db = Lab(lab.home)
                try:
                    db.action(self.path.strip("/"), action)
                finally:
                    db.db.close()
            except (ValueError, KeyError):
                self.send_error(409)
                return
            self.send_response(303)
            self.send_header("Location", self.path)
            self.end_headers()

        def do_GET(self):
            if self.headers.get("Host") not in {
                f"127.0.0.1:{port}",
                f"localhost:{port}",
            }:
                self.send_error(403)
                return
            try:
                db = Lab(lab.home)
                try:
                    body = render(db, self.path.strip("/"), token)
                finally:
                    db.db.close()
            except ValueError:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'",
            )
            self.end_headers()
            self.wfile.write(body)

    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


def main():
    parser = argparse.ArgumentParser(prog="arc")
    parser.add_argument("--home", default=os.environ.get("ARC_HOME", ".arc"))
    cmd = parser.add_subparsers(dest="cmd", required=True)
    setup = cmd.add_parser("setup")
    setup.add_argument("environment")
    setup.add_argument("--jobs", required=True, type=int)
    setup.add_argument("--kubeconfig", type=Path)
    setup.add_argument("--image")
    setup.add_argument("--executor", choices=("podman", "k3s"))
    for sub in ("dev-status", "dev-cancel"):
        cmd.add_parser(sub)
    for sub in ("gpu-status", "gpu-cancel"):
        cmd.add_parser(sub).add_argument("attempt")
    cmd.add_parser("planner-preflight").add_argument("--provider", action="store_true")
    approval = cmd.add_parser("approve-evaluator")
    approval.add_argument("proposal", type=Path)
    approval.add_argument("digest")
    job = cmd.add_parser("job")
    for field in ("prompt", "environment", "evaluator"):
        job.add_argument(field)
    for name in (
        "init",
        "doctor",
        "import",
        "configure",
        "validate",
        "approve",
        "check",
        "submit",
        "tick",
        "cancel",
        "result",
        "run",
        "start",
        "scheduler",
        "prioritize",
        "plan",
        "status",
        "report",
        "pause",
        "resume",
        "stop",
        "steer",
        "export",
        "dashboard",
    ):
        p = cmd.add_parser(name)
        if name == "import":
            p.add_argument("brief", type=Path)
        elif name in ("tick", "cancel", "result"):
            p.add_argument("job")
        elif name not in ("init", "doctor", "dashboard", "scheduler"):
            p.add_argument("campaign")
        if name in ("configure", "import"):
            p.add_argument(
                "--task", choices=["lookup", "count", "signal"], default="unassigned"
            )
        if name == "configure":
            p.add_argument("--trials", type=int, required=True)
            p.add_argument(
                "--candidate",
                choices=METHODS,
                action="append",
                help="allowed candidate, repeat to select several",
            )
            p.add_argument(
                "--planner-model",
                help="explicit allowance for one advisory subscription session",
            )
            p.add_argument("--effort", choices=["low", "medium", "high"], default="low")
            p.add_argument("--session-seconds", type=int, default=30)
            p.add_argument(
                "--image",
                help="pinned locally cached Python image for isolated evaluation",
            )
        if name in ("configure", "check", "submit"):
            p.add_argument("--target", choices=["local", "mock"], default="local")
        if name in ("check", "submit", "prioritize"):
            p.add_argument("method", choices=METHODS)
        if name == "plan":
            p.add_argument("--local-codex", action="store_true", required=True)
        if name == "approve":
            p.add_argument("digest")
        if name == "steer":
            p.add_argument("--file", type=Path, required=True)
        if name == "export":
            p.add_argument("--output", type=Path, required=True)
        if name == "run":
            p.add_argument("--once", action="store_true")
        if name == "report":
            p.add_argument("--markdown", action="store_true")
        if name == "dashboard":
            p.add_argument("--port", type=int, default=8765)
    a = parser.parse_args()
    try:
        lab = Lab(a.home)
        c = getattr(a, "campaign", None)
        n = a.cmd
        if n == "setup":
            from .profiles import setup

            if a.executor and a.environment != "scoped-edit-cpu":
                raise ValueError("executor selection requires scoped-edit-cpu")
            if a.environment == "scoped-edit-cpu":
                from . import edit_smoke
                if a.image or a.kubeconfig:
                    raise ValueError("fixed image and scoped projected identity required")
                out = edit_smoke.setup(lab, a.executor, a.jobs)
            elif a.environment == "dev-cpu":
                from .dev_cpu import setup as dev_setup

                if a.image or a.kubeconfig:
                    raise ValueError("fixed operator context required")
                out = dev_setup(lab, a.jobs)
            elif a.environment == "local-gpu":
                from .offline_gpu import setup as setup_local_gpu

                if a.kubeconfig or a.image:
                    raise ValueError(
                        "local-gpu has a fixed operator-owned image and no kubeconfig"
                    )
                out = setup_local_gpu(lab, a.jobs)
            elif a.environment == "gpu" and a.kubeconfig and a.image:
                from .gpu import setup_gpu

                out = setup_gpu(lab, a.kubeconfig, a.image, a.jobs)
            elif a.environment == "gpu":
                raise ValueError(
                    "operator setup needs scoped --kubeconfig and pinned --image"
                )
            else:
                out = setup(lab, a.environment, a.jobs)
        elif n in ("dev-status", "dev-cancel"):
            from .dev_cpu import status

            out = status(lab, n == "dev-cancel")
        elif n in ("gpu-status", "gpu-cancel"):
            from .gpu import inspect_gpu

            out = inspect_gpu(lab, a.attempt, n == "gpu-cancel")
        elif n == "planner-preflight":
            from .isolation import probe

            if a.provider:
                import subprocess

                script = Path(__file__).resolve().parents[1] / "runner" / "preflight"
                if subprocess.run([script], check=False).returncode:
                    raise ValueError("provider preflight failed; device login disabled")
                out = {"provider_preflight": "passed", "device_login_ready": True}
            else:
                out = probe(lab)
        elif n == "approve-evaluator":
            from .profiles import approve_version

            out = approve_version(lab, a.proposal, a.digest)
        elif n == "job":
            from .profiles import job

            if a.environment == "scoped-edit-cpu":
                from . import edit_smoke
                out = edit_smoke.job(lab, a.prompt, a.evaluator)
            elif a.environment == "dev-cpu":
                from .dev_cpu import job as dev_job

                out = dev_job(lab, a.prompt, a.evaluator)
            elif a.environment == "local-gpu":
                from .offline_gpu import job as local_gpu_job

                out = local_gpu_job(lab, a.prompt, a.evaluator)
            elif a.environment == "gpu":
                from .gpu import submit_gpu

                out = submit_gpu(lab, a.prompt, a.evaluator)
            else:
                out = job(lab, a.prompt, a.environment, a.evaluator)
        elif n == "init":
            out = {"home": str(lab.home), "schema": 2}
        elif n == "doctor":
            out = inspect()
        elif n == "import":
            out = lab.create(a.brief.read_bytes(), a.task)
        elif n == "configure":
            settings = (
                {
                    "model": a.planner_model,
                    "effort": a.effort,
                    "seconds": a.session_seconds,
                }
                if a.planner_model
                else None
            )
            out = lab.configure(
                c, a.task, a.trials, a.target, a.image, settings, a.candidate
            )
        elif n == "plan":
            from .local_codex import run_local

            out = run_local(lab, c)
        elif n == "prioritize":
            lab.prioritize(c, a.method)
            out = "priority recorded"
        elif n == "validate":
            out = lab.verify(c)
        elif n == "scheduler":
            while True:
                lab.schedule_once()
                time.sleep(2)
        elif n in ("approve", "start", "pause", "resume", "stop", "steer"):
            lab.action(
                c, n, a.file.read_text() if n == "steer" else getattr(a, "digest", "")
            )
            out = lab.campaign(c)["state"]
        elif n in ("check", "submit"):
            out = getattr(lab, "quote" if n == "check" else "submit")(
                c, a.method, a.target
            )
        elif n == "tick":
            out = lab.execute(a.job)
        elif n == "cancel":
            lab.cancel(a.job)
            out = lab.job(a.job)
        elif n == "result":
            out = lab.job(a.job)
        elif n == "run":
            out = lab.run(c, a.once)
        elif n in ("status", "report"):
            out = lab.report(c)
            if getattr(a, "markdown", False):
                out = markdown(out)
        elif n == "export":
            out = export(lab, c, a.output)
        elif n == "dashboard":
            serve(lab, a.port)
            return
        print(out if isinstance(out, str) else json.dumps(out, indent=2))
    except (ValueError, OSError, KeyError, RuntimeError) as exc:
        parser.exit(2, f"arc: {exc}\n")


if __name__ == "__main__":
    main()
