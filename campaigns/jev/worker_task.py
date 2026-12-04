"""A model authors one portable ranking-key expression. No generated code executes."""

import ast
import itertools
import json
from uuid import uuid4
from arc_lab import token_usage

TASK = {
    "task": "Author a Python tuple expression for sorting (score, doc_id) by descending score then ascending numeric doc_id. Return only JSON with one string field expression. Use only the names score and doc_id, unary minus, and a two-element tuple."
}


def evaluate(answer):
    if (
        not isinstance(answer, dict)
        or set(answer) != {"expression"}
        or not isinstance(answer["expression"], str)
        or len(answer["expression"]) > 128
    ):
        raise ValueError("invalid expression artifact")
    tree = ast.parse(answer["expression"], mode="eval").body

    def key(row):
        def field(node):
            if isinstance(node, ast.Name) and node.id in row:
                return row[node.id]
            if (
                isinstance(node, ast.UnaryOp)
                and isinstance(node.op, ast.USub)
                and isinstance(node.operand, ast.Name)
            ):
                return -field(node.operand)
            raise ValueError("unsupported expression")

        if not isinstance(tree, ast.Tuple) or len(tree.elts) != 2:
            raise ValueError("expected a pair")
        return tuple(field(node) for node in tree.elts)

    rows = [
        dict(score=s, doc_id=i) for s, i in itertools.product((-1, 0, 1), (1, 10, 20))
    ]
    if sorted(reversed(rows), key=key) != sorted(
        rows, key=lambda r: (-r["score"], r["doc_id"])
    ):
        raise ValueError("ranking-key evaluator failed")
    return {
        "expression": answer["expression"],
        "evaluator": "rank-key@1",
        "cases": len(rows),
    }


def run_task(state, db, limit, profile, invoke, *, task_id=None, task="rank-key", prediction=None, spec=None, catalog_pin=None, launch_check=None, repair_seed=None, original_spec=None, accepted_directory=None):
    from . import shortlist_patch, product_worker, task_catalog
    if spec is None and task not in ("rank-key", "shortlist-patch", "jev-cli-arity"):
        raise ValueError("unregistered worker task")
    if task == "shortlist-patch":
        from pathlib import Path
        if shortlist_patch.checksum(Path(shortlist_patch.__file__).read_bytes()) != "c361ad83d13d4f58d512f34ae9a374367530f57674d1bb7c0eabb4b63f010e53":
            raise ValueError("registered evaluator changed")
    if spec is not None:
        packet = task_catalog.packet(original_spec or spec, prediction)
        if "repair" in spec:
            from . import candidate_repair
            if profile.get("backend") != "codex-snapshot" or original_spec is None or spec["repair"]["original_task"] != original_spec["id"]:
                raise ValueError("repair requires registered original task and snapshot backend")
            packet = candidate_repair.seed_packet(packet, spec["repair"], repair_seed)
    elif task == "jev-cli-arity":
        from pathlib import Path
        if product_worker.sha(Path(product_worker.__file__).read_bytes()) != "7c2d603c6249931779b99ffa3803cfccac26b0f680e142863c52b1207c1ae748":
            raise ValueError("registered product evaluator changed")
        packet = product_worker.packet(prediction)
    else:
        packet = TASK if task == "rank-key" else shortlist_patch.packet()
    if (state / "loop.db").exists():
        raise ValueError("worker requires a separate state directory")
    # Persist an exclusive admission marker before any provider action.
    operation = str(uuid4())
    path = state / "worker.jsonl"
    with path.open("x") as journal:

        def record(value):
            print(json.dumps(value), file=journal, flush=True)

        provenance = dict(catalog_sha256=catalog_pin, task_sha256=product_worker.sha(json.dumps(spec, sort_keys=True).encode())) if spec else {}
        if spec and "repair" in spec:
            provenance["repair"] = spec["repair"]
        record(dict(operation=operation, task=task, **provenance, **profile))
        if launch_check:
            launch_check(db, operation)
        accepted = None
        if task == "jev-cli-arity" or spec is not None:
            from pathlib import Path
            with db:
                db.execute("BEGIN IMMEDIATE")
                bound = db.execute("SELECT 1 FROM sqlite_master WHERE name='accepted_source_store'").fetchone()
                if accepted_directory is not None:
                    location = str(Path(accepted_directory).resolve())
                    db.execute("CREATE TABLE IF NOT EXISTS accepted_source_store (singleton INTEGER PRIMARY KEY CHECK(singleton=1), directory TEXT NOT NULL)")
                    db.execute("INSERT OR IGNORE INTO accepted_source_store VALUES(1,?)", (location,))
                    if db.execute("SELECT directory FROM accepted_source_store").fetchone()[0] != location:
                        raise ValueError("accepted source directory differs from campaign binding")
                elif bound:
                    raise ValueError("campaign requires its accepted source directory")
        if accepted_directory is not None:
            from . import accepted_arity
            import os
            from . import accepted_scorer, accepted_field
            scorer = spec is not None and spec["evaluator"] == accepted_scorer.ID
            arity = task == "jev-cli-arity" or spec and spec["evaluator"] == task_catalog.ARITY
            field = spec is not None and spec["evaluator"] == task_catalog.FIELD
            if not (arity or scorer or field) or spec and "repair" in spec or profile.get("backend") != "codex-snapshot" or not launch_check:
                raise ValueError("accepted-source profile requires scoped CLI arity admission")
            campaign = db.execute("SELECT campaign_id FROM campaign_scope WHERE singleton=1").fetchone()[0]
            accepted, seed, dependencies = accepted_arity.prepare(accepted_directory, os.environ["ARC_JEV_PRODUCT_REPO"],
                                                    campaign, task_id or operation, packet, grader_pin=accepted_scorer.verify(spec) if scorer else
                                                    product_worker.sha(Path(accepted_field.__file__).read_bytes()+spec["evaluator_sha256"].encode()+spec["field"].encode()) if field else None, path=packet["path"])
        from arc_lab import patch_executor
        executor = patch_executor.selection(packet.get("environment_revision"))
        if executor == "k3s":
            if accepted is None or "worker_check" in packet:
                raise ValueError("k3s requires accepted source and structured edits without in-turn checks")
            patch_executor.preflight()
            record(dict(executor=executor, environment_revision=packet["environment_revision"]))
        if accepted is not None:
            patch_executor.bind(db, packet["environment_revision"], executor)
        if not token_usage.reserve(db, operation, limit, profile=profile,task_id=task_id,
                **({"repair": (spec["repair"]["original_worker"], product_worker.sha(json.dumps(spec["repair"],sort_keys=True).encode()))}
                   if spec and "repair" in spec else {})):
            record({"state": "budget exhausted"})
            return {"state": "budget exhausted"}

        def account(receipt):
            return token_usage.observe(
                db, operation, receipt.get("thread"), receipt.get("usage")
            )

        account.operation_id = operation
        if launch_check:
            from arc_lab.launcher import phase
            account.launch_phase = lambda name, code: phase(db, operation, name, code)
        if accepted is not None:
            account.launch_phase.worker_executor = executor
            account.launch_phase.tree_seed = seed
            account.launch_phase.vendor_seed = dependencies
            account.launch_phase.cargo_feedback = "worker_check" in packet
        try:
            answer, receipt = invoke(packet, account, profile)
            record({"receipt": receipt})
            if not account(receipt):
                raise ValueError("unknown worker usage")
            if executor == "k3s":
                if answer.get("base_sha256") != packet["base_sha256"] or answer.get("path") != packet["path"]:
                    raise ValueError("worker answer does not match admitted base")
                base = {key:packet[key] for key in ("path","base_sha256","source")}
                proposal = getattr(account.launch_phase, "scoped_edits", None)
                if proposal is None:
                    raise ValueError("provider omitted scoped edit artifact")
                assembled = patch_executor.execute(operation, dict(base=base,proposal=proposal),state/"executor")
                if assembled != answer:
                    raise ValueError("provider and worker candidate differ")
                answer = assembled
            if spec or task == "jev-cli-arity":
                try:
                    if spec and "repair" in spec:
                        answer = candidate_repair.grade_answer(answer, spec["repair"])
                    if accepted is not None:
                        artifact = (accepted_scorer.evaluate(accepted, task_id or operation, answer, spec) if scorer
                                    else accepted_field.evaluate(accepted, task_id or operation, answer, spec) if field
                                    else accepted_arity.evaluate(accepted, task_id or operation, answer))
                    else:
                        artifact = task_catalog.evaluate(answer, state, original_spec or spec) if spec else product_worker.evaluate(answer, state)
                    artifact.update(provenance)
                    if artifact["verdict"] != "passed":
                        raise ValueError("independent acceptance rejected")
                except ValueError as exc:
                    from arc_lab.bounded_loop import WorkerRejected, digest
                    reason = str(exc)
                    if reason not in ("outside registered product source", "invalid Rust argument guard", "invalid Rust field filter",
                                      "independent acceptance rejected", "invalid scorer edit", "outside registered field grammar"):
                        raise
                    record(dict(state="failed", reason=reason, task_id=task_id, operation=operation))
                    raise WorkerRejected(operation, receipt["output_sha"], digest(path.read_bytes()), reason) from None
            else:
                artifact = evaluate(answer) if task == "rank-key" else shortlist_patch.evaluate(answer, state)
        except Exception as exc:
            from arc_lab.bounded_loop import WorkerRejected
            from arc_lab.inference import Failure
            import re
            if isinstance(exc, patch_executor.Rejected):
                record(dict(state="failed", reason=str(exc), operation=operation, task_id=task_id))
                raise WorkerRejected(operation, receipt["output_sha"], digest(path.read_bytes()), str(exc)) from None
            if (isinstance(exc, Failure) and exc.kind == "invalid_output"
                    and re.fullmatch("[a-f0-9]{64}", exc.output_sha or "")
                    and exc.usage.final and exc.usage.receipt_id and token_usage.counts(exc.usage.counters)
                    and db.execute("SELECT thread,input_total,output_total FROM codex_attempts WHERE operation=?",(operation,)).fetchone()
                    == (exc.usage.receipt_id,*token_usage.counts(exc.usage.counters))
                    and set(state.iterdir()) == {path}):
                from arc_lab.bounded_loop import digest
                record(dict(state="failed",reason="invalid structured worker output",operation=operation,
                            task_id=task_id,output_sha=exc.output_sha,
                            subtype=exc.subtype if exc.subtype in ("compile_check_failed","wrong_fields","outside_path","edit_count","unchanged","artifact_lost","invalid_content",
                            "nonunique_or_missing_anchor","overlapping_edits","source_size","envelope_size","malformed_json","invalid_utf8") else "invalid_message"))
                raise WorkerRejected(operation,exc.output_sha,digest(path.read_bytes()),"invalid structured worker output") from None
            if not isinstance(exc, WorkerRejected):
                record({"state": "failed", "reason": type(exc).__name__})
            raise
        result = dict(
            state="completed", artifact=artifact, operation=operation, **profile
        )
        record(result)
        return result


rank_key = run_task
