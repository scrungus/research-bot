"""Private, two-decision continuation of the original Jev commission."""

import argparse
from contextlib import ExitStack, closing
from collections import Counter, defaultdict
import csv
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
from arc_lab import launcher
from .fixture_inference import Fixture
from arc_lab.inference import Failure, invoke, request_for, validate
from arc_lab.codex_inference import Codex, SnapshotCodex
from arc_lab.bounded_loop import DispatchBlocked, run, encode, digest
from arc_lab.receipt_waiver import blocks
from arc_lab.token_usage import campaign_scope
from arc_lab.role_profiles import selection, profiles
from .direction import profile, winnow, replay

ROOT = Path(__file__).resolve().parents[2]
ORIGINAL = "535ab8e3159aa8bd16ab6d91fb21a450a28fac4386ae1313765fdba80faa4898"
DEC3_REPORT = "6e498541880739b510b386382f00f76780bed4f0558f21e0ff0e40942bd67252"
DEC3_START = "d52f4990cd6886f087bffeff588da0ef93fb3bebecdf12531463674b83d1da41"
FILES = {
    "corpus.parquet": "243324b35f03d82bd6d98a5f575966876e86cad7ce16e5333a35b1b793dc4f45",
    "queries.parquet": "1c37956c5dc8b810b60302323c24d1a9e79e26411ba8f5ad9d0888642e2a9034",
    "train.tsv": "a53f2114831916c096b6c37d9e54da68cef4efdcdbd5ed46533601af972acf1d",
}
MENU = {
    "bm25": "H2/B0: score complete pinned SciFact corpus using BM25 on first 32 numerically ordered train qrel queries; known-relevant recall@1/5/10/50/100. CPU. No model and no scorer-relative oracle.",
    "composition": "H5: CPU structural count, compare exact pair memoisation vs complete-query caching on 96 novel ordered query compositions from overlapping candidate pools. No latency inference.",
    **{
        k: f"H3: actual Winnow CUDA paired cache/direct wall p50/p95 on 96 two-candidate queries with {n} zero-or-partial misses (queries containing misses), same singleton protocol."
        for k, n in [("rare3", 3), ("rare5", 5), ("rare8", 8)]
    },
}


def brief(path):
    original = path.read_bytes()
    if digest(original) != ORIGINAL:
        raise ValueError("wrong private original")
    removed = {3, 19, 154, 156, 158, 159, 166, 233, 234, 241, 248}
    lines = original.decode().splitlines()
    lines[173] = lines[173].split(". ", 1)[1]
    lines[-1] = lines[-1].split(" Begin by")[0]
    return "\n".join(s for i, s in enumerate(lines, 1) if i not in removed) + "\n"


BACKENDS = {"codex": Codex, "codex-snapshot": SnapshotCodex, "fixture": Fixture}


def plan(packet, account, profile=None):
    profile = profile or selection("mastermind")
    factory = BACKENDS[profile.get("backend", "codex")]
    adapter = factory(getattr(account, "profile_slot", None)) if issubclass(factory, Codex) else factory()
    try:
        return invoke(adapter, request_for(packet, profile, getattr(account, "operation_id", None)), account, profile)
    except Failure as exc:
        if exc.kind == "deadline" and isinstance(exc.__cause__, subprocess.TimeoutExpired):
            raise exc.__cause__
        raise


def dataset(root):
    import duckdb

    for name, pin in FILES.items():
        if digest((root / name).read_bytes()) != pin:
            raise ValueError("dataset digest mismatch")
    con = duckdb.connect()

    def read(name, cols):
        return con.execute(
            "SELECT " + cols + " FROM read_parquet(?)", [str(root / name)]
        ).fetchall()

    docs = read("corpus.parquet", "cast(_id as integer),title || ' ' || text")
    queries = dict(read("queries.parquet", "cast(_id as integer),text"))
    gold = defaultdict(set)
    with (root / "train.tsv").open() as f:
        for row in csv.DictReader(f, delimiter="\t"):
            if float(row["score"]) > 0:
                gold[int(row["query-id"])].add(int(row["corpus-id"]))
    con.close()
    return docs, queries, gold


def bm25_index(docs):
    tok = lambda text: re.findall(r"[a-z0-9]+", text.lower())
    tokens = [(i, Counter(tok(t))) for i, t in docs]
    df = Counter()
    total = 0
    for _, c in tokens:
        df.update(c.keys())
        total += c.total()
    n = len(docs)
    avg = total / n

    def ranked(query):
        terms = set(tok(query))

        def rank(item):
            i, c = item
            norm = 1.2 * (0.25 + 0.75 * c.total() / avg)
            return (
                -sum(
                    math.log1p((n - df[t] + 0.5) / (df[t] + 0.5))
                    * c[t]
                    * 2.2
                    / (c[t] + norm)
                    for t in sorted(terms)
                    if c[t]
                ),
                i,
            )

        return [i for i, _ in sorted(tokens, key=rank)[:100]]

    return ranked


def lexical(root):
    docs, queries, gold = dataset(root)
    n = len(docs)
    ranked = bm25_index(docs)
    records = []
    for q in sorted(gold)[:32]:
        ranking = ranked(queries[q])
        records.append(
            {
                str(k): len(gold[q].intersection(ranking[:k])) / len(gold[q])
                for k in (1, 5, 10, 50, 100)
            }
        )
    return dict(dataset=FILES, n_docs=n, rows=records), dict(
        n_queries=len(records),
        n_docs=n,
        macro_known_recall={
            k: sum(r[k] for r in records) / len(records) for k in records[0]
        },
    )


def scan_design(docs, queries, gold, *, shared=False):
    # Label-enriched development pools. Selection never uses either scoring function.
    by_id = dict(docs)

    def order(label, values):
        return sorted(
            values, key=lambda i: (digest(f"scifact-subset-v1/{label}/{i}".encode()), i)
        )

    pools = []
    ordered = order("query", gold)
    selected = ordered[6:12] if shared else ordered[:6]
    if shared:
        positives = set.union(*(set(gold[q]) for q in selected))
        if len(positives) > 24:
            raise ValueError("fixed corpus too small")
        common = sorted(
            [
                *positives,
                *order("shared-corpus", by_id.keys() - positives)[
                    : 24 - len(positives)
                ],
            ]
        )
    for q in selected:
        positive = order(f"{q}/positive", gold[q])[0]
        ids = sorted([positive, *order(f"{q}/distractor", by_id.keys() - gold[q])[:23]])
        if shared:
            ids = common
        if len(ids) != 24:
            raise ValueError("incomplete candidate pool")
        lexical_rank = bm25_index([(i, by_id[i]) for i in ids])(queries[q])
        pools.append(
            dict(
                q=q,
                ids=ids,
                bm25=lexical_rank,
                known=sorted(gold[q]),
                cases=[
                    {
                        "state": f"LEFT: {queries[q]}\nRIGHT: {by_id[i]}",
                        "relation": "is supported by",
                    }
                    for i in ids
                ],
            )
        )
    if len(pools) != 6:
        raise ValueError("incomplete query sample")
    return pools


def scan_metrics(pools, rows):
    if len(rows) != 144:
        raise ValueError("incomplete scan")
    records = []
    for j, pool in enumerate(pools):
        group = rows[j * 24 : (j + 1) * 24]
        if any(
            r["model"] != winnow.MODEL
            or r["state_truncated"] is not False
            or r.get("routing")
            or r["usage"]["input_tokens"] <= 0
            for r in group
        ):
            raise ValueError("wrong model or incomplete input")
        scores = [r["answers"]["r"]["probabilities"]["yes"] for r in group]
        if not all(math.isfinite(v) and 0 <= v <= 1 for v in scores):
            raise ValueError("invalid score")
        oracle = sorted(zip(pool["ids"], scores), key=lambda x: (-x[1], x[0]))
        top = {i for i, _ in oracle[:3]}
        known = set(pool["known"])
        for k in (3, 6, 12, 24):
            candidates = set(pool["bm25"][:k])
            records.append(
                dict(
                    q=pool["q"],
                    k=k,
                    coverage=len(candidates & top) / 3,
                    recall_all=len(candidates & known) / len(known),
                    recall_pool=len(candidates & known)
                    / len(known.intersection(pool["ids"])),
                )
            )
    return {
        str(k): {
            metric: sum(r[metric] for r in records if r["k"] == k) / 6
            for metric in ("coverage", "recall_all", "recall_pool")
        }
        for k in (3, 6, 12, 24)
    }


def judged(pools, rows):
    def dcg(ranking, known):
        return sum(
            (i in known) / math.log2(rank + 2) for rank, i in enumerate(ranking[:10])
        )

    result = defaultdict(list)
    for j, p in enumerate(pools):
        known = set(p["known"])
        ideal = sum(1 / math.log2(i + 2) for i in range(min(10, len(known))))
        scores = {
            i: r["answers"]["r"]["probabilities"]["yes"]
            for i, r in zip(p["ids"], rows[j * 24 : (j + 1) * 24], strict=True)
        }
        result["bm25"].append(dcg(p["bm25"], known) / ideal)
        for depth in (3, 6, 12, 24):
            rank = sorted(p["bm25"][:depth], key=lambda i: (-scores[i], i))
            result[str(depth)].append(dcg(rank, known) / ideal)
    return {k: sum(v) / len(v) for k, v in result.items()}


def dispatch(key, base):
    if key in ("scan", "shared_scan"):
        pools = scan_design(*dataset(base / "artifacts"), shared=key == "shared_scan")
        cfg = winnow.contract(base / "winnow-art")
        raw = profile.execute(
            base / "winnow-art",
            winnow=True,
            scan=[c for pool in pools for c in pool["cases"]],
        )
        summary = scan_metrics(pools, raw["rows"])
        if key == "shared_scan":
            summary["binary_qrel_ndcg10"] = judged(pools, raw["rows"])
        return dict(cfg=cfg, pools=pools, raw=raw), summary
    if key == "bm25":
        return lexical(base / "artifacts")
    if key == "composition":
        trace = [(i % 12, (i // 12 + i) % 12 + 12) for i in range(96)]
        summary = dict(
            queries=len(trace),
            pair_calls=len(set(j for pair in trace for j in pair)),
            query_cache_pair_calls=2 * len(set(trace)),
            direct_calls=2 * len(trace),
        )
        return dict(trace=trace, summary=summary), summary
    if key not in ("rare3", "rare5", "rare8"):
        raise ValueError("unsupported experiment")
    root = base / "winnow-art"
    cfg = winnow.contract(root)
    raw = profile.execute(root, winnow=True, replay=True, scenario=key)
    return dict(cfg=cfg, raw=raw), replay.summarize(raw, (key,))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("base", type=Path)
    parser.add_argument("state", type=Path)
    parser.add_argument("--continuation", type=Path)
    parser.add_argument("--resume-dec3", action="store_true")
    parser.add_argument("--dry-scan", action="store_true")
    parser.add_argument("--token-limit", type=int, help="persistent ARC campaign token admission limit (input + output)")
    parser.add_argument("--continuation-trials", type=int, choices=range(1,13), help="maximum registered trials in a scoped serial continuation (default 1)")
    parser.add_argument("--emergency-max-calls", type=int, help="optional per-tranche planner safety stop")
    parser.add_argument("--role-config", type=Path, help="JSON with independent mastermind and worker model/effort pairs")
    parser.add_argument("--offer-environment-review", action="store_true", help="offer the registered environment proposal to the serial planner")
    parser.add_argument("--accepted-source", type=Path, help="campaign-local accepted Git store for the serial CLI arity worker")
    parser.add_argument("--worker-task", choices=["rank-key", "shortlist-patch", "jev-cli-arity"], help="separately admit one offline-evaluated coding artifact")
    parser.add_argument("--enable-worker-task", choices=["rank-key", "shortlist-patch", "jev-cli-arity"],
                        help="allow the mastermind to delegate this fixed task once in this tranche")
    parser.add_argument("--worker-catalog", type=Path, help="enable tasks from a pinned operator manifest")
    parser.add_argument("--worker-catalog-sha256", help="independently approved digest of the task catalog")
    parser.add_argument("--async-policy", type=Path, help="bounded asynchronous catalog workers")
    parser.add_argument("--async-policy-sha256")
    parser.add_argument("--worker-only", action="store_true", help="offer only the registered implementation worker and stop")
    parser.add_argument("--token-limit-mode", choices=["hard","soft"], help="initial mode for a new metered campaign; assert saved mode thereafter")
    parser.add_argument("--set-token-limit-mode", choices=["hard","soft"],
                        help="set policy at an idle boundary and exit without launching a tranche")
    parser.add_argument("--compact-handoff", action="store_true")
    parser.add_argument("--recall-evidence", action="append", default=[])
    for role in ("mastermind", "worker"):
        parser.add_argument("--" + role + "-backend", choices=tuple(BACKENDS), default="codex")
    args = parser.parse_args()
    if args.continuation_trials is not None and (not args.continuation or args.resume_dec3 or args.async_policy
            or args.set_token_limit_mode or args.worker_task or args.dry_scan):
        parser.error("--continuation-trials requires a serial campaign continuation")
    trial_limit = 3 if args.resume_dec3 else (args.continuation_trials or 1) if args.continuation else 2
    from .handoff import compact, checkpoint, recall_delta, attach_recall
    if args.recall_evidence and not args.compact_handoff:
        parser.error("recall requires compact handoff")
    if bool(args.worker_catalog) != bool(args.worker_catalog_sha256):
        parser.error("worker catalog and digest must be supplied together")
    catalog = {}
    if args.worker_catalog:
        if args.worker_task or args.enable_worker_task or args.dry_scan or args.set_token_limit_mode:
            parser.error("use a catalog only for a commission")
        from .task_catalog import load
        catalog = load(args.worker_catalog, args.worker_catalog_sha256)
    if bool(args.async_policy) != bool(args.async_policy_sha256):
        parser.error("async policy and digest required together")
    async_config = None
    accepted_async = bool(args.accepted_source and args.async_policy)
    if accepted_async:
        if args.worker_catalog or args.enable_worker_task:
            parser.error("accepted async uses the fixed accepted Rust catalog only")
        from .accepted_async import CATALOG, Progression
        catalog = dict(CATALOG)
    if args.async_policy:
        if not catalog or not args.worker_only:
            parser.error("async pilot requires --worker-only and --worker-catalog")
        if any(key in os.environ for key in ("ARC_WORKER_EXECUTORS_FILE", "ARC_WORKER_EXECUTORS_SHA256")):
            raise ValueError("explicit worker executor registries require serial admission")
        from . import async_workers
        async_config = async_workers.policy(args.async_policy, args.async_policy_sha256, catalog)
        if args.emergency_max_calls is not None:
            async_config["planner_calls"] = min(async_config["planner_calls"], args.emergency_max_calls)
    if args.offer_environment_review and (not args.accepted_source or args.async_policy or args.worker_only):
        parser.error("environment proposals require a serial mixed accepted-source commission")
    if args.accepted_source and not accepted_async and not (catalog or args.enable_worker_task == "jev-cli-arity"):
        parser.error("accepted source requires the serial registered CLI arity worker")
    if args.worker_only and not (args.enable_worker_task or catalog):
        parser.error("--worker-only requires --enable-worker-task")
    if args.token_limit_mode and (args.dry_scan or args.worker_task):
        parser.error("initial mode is a commission setting")
    if args.set_token_limit_mode and (args.token_limit_mode or args.worker_task or args.enable_worker_task or args.resume_dec3 or args.continuation or args.dry_scan or args.role_config or args.emergency_max_calls is not None):
        parser.error("policy changes are standalone operations")
    if args.enable_worker_task and (args.worker_task or args.dry_scan):
        parser.error("enable delegation only for a commission run")
    if args.worker_task and (args.dry_scan or args.emergency_max_calls is not None):
        parser.error("worker task is a separate single admission")
    names = {r: getattr(args, r + "_backend") for r in ("mastermind", "worker")}
    if args.accepted_source and names["worker"] != "codex-snapshot":
        parser.error("accepted source requires --worker-backend codex-snapshot")
    if args.async_policy and not accepted_async and names["worker"] == "codex-snapshot":
        parser.error("snapshot workers require a serial commission")
    roles = profiles(args.role_config, backend_names=names)
    adapters = {}
    for role, settings in roles.items():
        name = names[role]
        if name != "codex":
            settings["backend"] = name
        adapters[role] = BACKENDS[name]()
        validate(adapters[role], request_for({"path":"src/main.rs"} if name=="codex-snapshot" else {}, settings))
    def readiness(role):
        def check(db, operation):
            launcher.preflight(db, operation, adapters[role].ready)
        return check

    custom_backend = any("backend" in settings for settings in roles.values())
    if args.emergency_max_calls is not None and args.emergency_max_calls < 1:
        parser.error("--emergency-max-calls must be positive")
    if args.token_limit is not None and args.token_limit < 0:
        parser.error("--token-limit must be nonnegative")
    base = args.base.resolve()
    if args.dry_scan:
        pools = scan_design(*dataset(base / "artifacts"))
        cases = [c for p in pools for c in p["cases"]]
        print(
            json.dumps(
                dict(
                    queries=len(pools),
                    cases=len(cases),
                    design_sha256=digest(encode(pools)),
                    max_input_bytes=max(len(c["state"].encode()) for c in cases),
                )
            )
        )
        return
    os.umask(0o077)

    with ExitStack() as stack:
        # Serialize all tranches at this research base, including first-time
        # enablement racing a launch that omitted --token-limit.
        base_fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, base_fd)
        fcntl.flock(base_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        scope_path = base / "codex-campaign.sqlite3"
        campaign_db = campaign_id = limit = None
        existing_meter = scope_path.exists()
        bootstrap = False
        if args.set_token_limit_mode:
            from arc_lab.limit_policy import configure
            if not existing_meter:
                raise ValueError("policy-only change requires an existing campaign meter")
            meter = stack.enter_context(closing(sqlite3.connect(scope_path.as_uri()+"?mode=rw",uri=True)))
            row = meter.execute("SELECT campaign_id,token_limit FROM campaign_scope WHERE singleton=1").fetchone()
            if not row or (args.token_limit is not None and args.token_limit != int(row[1])):
                raise ValueError("expected limit differs from existing campaign budget")
            print(json.dumps(dict(campaign_id=row[0], **configure(meter,args.set_token_limit_mode,int(row[1])))))
            return
        if existing_meter:
            campaign_db = stack.enter_context(closing(sqlite3.connect(scope_path)))
            campaign_id, limit = campaign_scope(campaign_db, args.token_limit)
        args.state.mkdir(mode=0o700,exist_ok=True)
        lock = stack.enter_context((args.state / "lock").open("a"))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.worker_task:
            if not existing_meter or args.continuation or args.resume_dec3:
                raise ValueError("worker requires an existing campaign token budget and a separate state directory")
            from .worker_task import rank_key
            print(json.dumps(rank_key(args.state, campaign_db, limit, roles["worker"], plan, task=args.worker_task, launch_check=readiness("worker"))))
            return
        filtered = brief(base / "brief.md")
        commission = dict(
            original_sha256=ORIGINAL,
            filtered_sha256=digest(filtered.encode()),
            brief=filtered,
            status="Already provisioned: fixed Winnow E4B Q8_0, Ollaya v0.18.0 and checked adapters. Do not rebuild evaluator/environment or reselect model. CPU exact cache passed false/reopen/version/error checks. Directional dev: Decima 12/36, Laya 19/36, Winnow 35/36 and 11/12 full triples. Cross-encoder CPU/GPU parity on eight development pairs only. Fixed-cache single run on 96 two-candidate queries: direct p50/p95 79.981/82.648ms vs cached .076/42.792ms, 162/192 hits. Unique control direct 79.903/82.632ms vs cache 80.168/82.386ms, zero hits. No retrieval or holdout quality established. H1-H6 remain open at general workload level.",
            bounds="Sealed holdout, two planner calls, two serial experiments max, 240s worker deadline per GPU job, 1200s total; no purchases, exploration tools, new models or environment setup.",
        )
        if args.role_config or custom_backend:
            commission["role_profiles"]=roles
        menu = dict(MENU)
        if args.continuation:
            prior = stack.enter_context(closing(sqlite3.connect(
                args.continuation.resolve().as_uri() + "?mode=ro", uri=True
            )))
            row = prior.execute(
                "SELECT payload,sha FROM loop_events WHERE kind='finished'"
            ).fetchone()
            if row is None:
                raise ValueError("predecessor has no completed report")
            blob, pin = row
            report = json.loads(blob)
            scoped_prior = report.get("campaign_id")
            if args.continuation_trials is not None and not scoped_prior:
                raise ValueError("trial override requires a registered metered predecessor")
            if scoped_prior and scoped_prior != campaign_id:
                raise ValueError("continuation belongs to a different campaign")
            if digest(blob) != pin:
                raise ValueError("unverified predecessor")
            if scoped_prior:
                if args.resume_dec3 or not campaign_db.execute(
                    "SELECT 1 FROM campaign_reports WHERE sha=?", (pin,)
                ).fetchone():
                    raise ValueError("unverified predecessor")
                if catalog:
                    # A worker checkpoint may sit between the new tranche and its research predecessor.
                    # Restore only verified evidence context, never past permissions or dispatch bounds.
                    starts = prior.execute("SELECT payload,sha FROM loop_events WHERE kind='start'").fetchall()
                    if len(starts) != 1 or digest(starts[0][0]) != starts[0][1]:
                        raise ValueError("invalid predecessor start")
                    start = json.loads(starts[0][0])
                    previous = start["commission"]
                    if start["campaign_id"] != campaign_id or previous["filtered_sha256"] != commission["filtered_sha256"]:
                        raise ValueError("research objective changed")
                    contexts = []
                    ancestor = previous.get("prior_report")
                    if ancestor:
                        ancestor_pin = digest(encode(ancestor))
                        if ancestor_pin != previous.get("prior_report_sha256") or not campaign_db.execute(
                                "SELECT 1 FROM campaign_reports WHERE sha=?", (ancestor_pin,)).fetchone():
                            raise ValueError("unverified research ancestor")
                        contexts.append(dict(report_sha256=ancestor_pin, results=ancestor["results"],
                                             last_decision=ancestor["last_decision"]))
                    commission["research_context"] = (report.get("research_context", []) + contexts)[-4:]
                commission["budget_reconciliation"] = (
                    "Continue from the recorded campaign report. This tranche permits "
                    f"up to {trial_limit} serial trials within the existing worker and wall deadlines."
                )
            elif pin == DEC3_REPORT and not args.resume_dec3:
                bootstrap = True
                if args.token_limit is None and not existing_meter:
                    raise ValueError("December bootstrap requires an explicit token limit")
                starts = prior.execute("SELECT payload FROM loop_events WHERE kind='start'").fetchall()
                if len(starts) != 1 or digest(starts[0][0]) != DEC3_START:
                    raise ValueError("unverified December commission")
                previous = json.loads(starts[0][0])["commission"]
                if previous["original_sha256"] != ORIGINAL or previous["brief"] != filtered:
                    raise ValueError("December brief mismatch")
                commission["december_commission"] = previous
                commission["bounds"] = previous["bounds"]
                commission["budget_reconciliation"] = (
                    "December work is complete. Use its decision and earlier evidence. "
                    "Token accounting begins at enablement; historical consumption is excluded."
                )
                for earlier in (previous["prior_report"], previous["prior_second_report"]):
                    for experiment in earlier["results"]:
                        menu.pop(experiment["choice"], None)
            else:
                if pin != "367fe6dc52294185fc5e35893dc02d0178375eff3125847a39ed0369fd28b0f7":
                    raise ValueError("unverified predecessor")
                commission["budget_reconciliation"] = (
                    "Count eleven prior activities conservatively, including the failed B2 admission and the one-request CUDA packaging check. Original 12-attempt envelope leaves one dispatch. Second call may interpret and stop. GPU ceilings leave more than one 240-second reservation."
                )
            commission["remaining_trial_slots"] = trial_limit
            if scoped_prior:
                commission["bounds"] = commission["bounds"].replace("two serial experiments max", f"{trial_limit} serial trials max")
            commission["prior_report"] = report
            commission["prior_report_sha256"] = pin
            if scoped_prior and any(r["choice"]=="specify_build" for r in report["results"]):
                for payload, event_pin in prior.execute("SELECT payload,sha FROM loop_events WHERE kind='decision' ORDER BY id DESC"):
                    if digest(payload)!=event_pin:
                        raise ValueError("invalid build request provenance")
                    request=json.loads(payload)["decision"]
                    if request["choice"]=="specify_build":
                        commission["build_request_evidence"]=dict(
                            status="Requested build has no executable worker binding. Select an approved capability or report the missing setup.",
                            rationale=request["rationale"], prediction=request["prediction"], decision_event_sha256=event_pin)
                        break
            for experiment in report["results"]:
                menu.pop(experiment["choice"], None)
            if not scoped_prior and not bootstrap:
                menu["scan"] = (
                    "H2: exhaustive fixed Winnow score on 6 hash-sampled SciFact training queries and 24 fixed documents each (1 known positive plus 23 hash-sampled non-qrel documents). BM25 uses the same pool. Measure scorer-relative top-3 coverage and known-qrel recall at depths 3/6/12/24. 144 singleton calls, 240s deadline, no fallback/truncation; development only."
                )
        if args.resume_dec3:
            if (
                not args.continuation
                or args.state.resolve() != base / "commission-dec3"
            ):
                raise ValueError("fixed tranche identity required")
            prior2 = sqlite3.connect(
                (base / "commission-tranche-2/loop.db").as_uri() + "?mode=ro", uri=True
            )
            report2 = None
            for kind, b, h in prior2.execute(
                "SELECT kind,payload,sha FROM loop_events ORDER BY id"
            ):
                if digest(b) != h:
                    raise ValueError("prior ledger mismatch")
                if (
                    kind == "finished"
                    and h
                    == "6d62c1c816bd7b66cf7d151349fd366175c5ae984ad0f892fa2892456f83d9b1"
                ):
                    report2 = json.loads(b)
            if not report2:
                raise ValueError("missing verified second report")
            commission.update(
                prior_second_report=report2,
                remaining_trial_slots=trial_limit,
                budget_reconciliation="Previous envelope consumed 12 attempts and 4 live campaign planner calls. Fresh authorized tranche: up to three attempts, four planner calls, serial, 240 GPU seconds per attempt (720s total maximum), 1200 wall seconds. Stop when appropriate.",
                bounds="Use fixed existing capabilities, no paid inference, new services or access. Holdout remains sealed.",
                additional_evidence="Six prior pools: BM25 ranks of Winnow top three in scorer order: (1,5,2), (1,2,4), (1,10,20), (1,19,8), (1,6,8), (1,12,8). All six benefit by widening 3 to 12. Uniform 12 retains 16/18. Overlap is not relevance. SciFact document qrels are incomplete evidence-retrieval judgments; evidence can refute as well as support a claim, whereas frozen Winnow question asks support. Treat unjudged as zero only for conventional observed-qrel metrics. These are training pools enriched for known positives.",
            )
            menu.pop("scan")
            menu["shared_scan"] = (
                "Prior planner's requested fixed-corpus development sweep. Six disjoint hash-selected training queries on the SAME 24 documents including their known positives plus hash-sampled others; compare BM25 and frozen Winnow reranking with binary-qrel nDCG@10 and scorer-relative coverage at 3/6/12/24. 144 fixed calls, no new labels, no holdout."
            )
        repair_seed = None
        if (args.continuation and scoped_prior and catalog and not args.async_policy
                and names["worker"] == "codex-snapshot" and not args.accepted_source):
            from .candidate_repair import offer
            repair = offer(report,args.continuation.resolve().parent,catalog,args.worker_catalog_sha256,campaign_db)
            if repair:
                repair_spec,repair_seed = repair
                catalog = dict(catalog, **{repair_spec["id"]: repair_spec})
        if catalog:
            if not existing_meter and args.token_limit is None:
                raise ValueError("catalog workers require a shared campaign token budget")
            if args.worker_only:
                menu.clear()
            menu.update({"worker:" + name: spec["objective"] for name, spec in catalog.items()})
            commission["worker_catalog_sha256"] = args.worker_catalog_sha256
        if args.enable_worker_task:
            if not existing_meter and args.token_limit is None:
                raise ValueError("automatic delegation requires a shared campaign token budget")
            if args.worker_only:
                menu.clear()
            menu["worker:" + args.enable_worker_task] = "Implement and independently test a bounded synthetic SQL shortlist patch." if args.enable_worker_task == "shortlist-patch" else "Commission a worker to author a ranking-key expression and independently verify sort direction and tie behavior on the fixed synthetic fixture."
            if args.enable_worker_task == "jev-cli-arity":
                menu["worker:jev-cli-arity"] = "Commission a scoped Rust guard for the pinned Jev Engine CLI. Predict the observable outcome for surplus arguments and preservation of valid invocations."
            commission["enabled_worker_task"] = args.enable_worker_task
        if bootstrap:
            state_path = str(args.state.resolve())
            if existing_meter:
                has_origin = campaign_db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meter_origin'"
                ).fetchone()
                if not has_origin or campaign_db.execute(
                    "SELECT predecessor,state_path FROM meter_origin"
                ).fetchall() != [(DEC3_REPORT, state_path)]:
                    raise ValueError("December bootstrap cannot replace an existing meter")
            elif (args.state / "loop.db").exists():
                raise ValueError("December bootstrap requires a new tranche directory")
        if not existing_meter and args.token_limit is not None:
            campaign_db = stack.enter_context(closing(sqlite3.connect(scope_path)))
            campaign_id, limit = campaign_scope(
                campaign_db, args.token_limit,
                origin=(DEC3_REPORT, state_path) if bootstrap else None,
            )
        if args.token_limit_mode:
            from arc_lab import limit_policy
            if campaign_db is None:
                raise ValueError("token limit mode requires a metered campaign")
            if existing_meter:
                if args.token_limit_mode != limit_policy.mode(campaign_db):
                    raise ValueError("saved mode differs; use the standalone policy change")
            else:
                limit_policy.configure(campaign_db,args.token_limit_mode,limit)
        if limit is not None:
            commission["bounds"] = commission["bounds"].replace("two planner calls, ", "")
            if args.resume_dec3:
                commission["budget_reconciliation"] = commission["budget_reconciliation"].replace(
                    "four planner calls, ", "")
            commission["planner_budget"] = "Planner admission uses the shared campaign token budget."
        environment_offer = None
        if args.offer_environment_review:
            from . import environment_review
            review_db = stack.enter_context(closing(environment_review.connect(base,args.accepted_source)))
            environment_offer = environment_review.offer(review_db)
            if environment_offer:
                menu[environment_review.ACTION] = environment_offer["objective"]
                commission["environment_review"] = environment_offer
        def dispatch_selected(key, task_id=None, prediction=None):
            if environment_offer and key == environment_review.ACTION:
                result = environment_review.propose(review_db,environment_offer,prediction)
                return result,result
            if not key.startswith("worker:"):
                return dispatch(key, base)
            name = key[7:]
            if (name != args.enable_worker_task and name not in catalog) or campaign_db is None or limit is None:
                raise ValueError("worker delegation disabled")
            from .worker_task import rank_key
            from arc_lab.token_usage import summary
            usage = summary(campaign_db)
            if blocks(usage):
                raise DispatchBlocked("Codex usage unknown")
            if usage["known_tokens"] >= min(limit,usage.get("measured_admission_ceiling",limit)):
                raise DispatchBlocked("token limit reached")
            worker_state = args.state / ("delegated-" + name)
            worker_state.mkdir(mode=0o700)
            result = rank_key(worker_state, campaign_db, limit, roles["worker"], plan,task_id=task_id, task=name, prediction=prediction, spec=catalog.get(name), accepted_directory=args.accepted_source, catalog_pin=args.worker_catalog_sha256, launch_check=readiness("worker"),
                              **({"repair_seed":repair_seed,"original_spec":catalog[catalog[name]["repair"]["original_task"]]}
                                 if name in catalog and "repair" in catalog[name] else {}))
            if result["state"] == "budget exhausted":
                raise DispatchBlocked("token limit reached")
            artifact = result["artifact"]
            # Only evaluator-controlled metadata enters the mastermind packet.
            return result, dict(verdict=artifact.get("verdict", "passed"), **{k: artifact[k] for k in ("patch_sha256", "evaluator_sha256", "snapshot_sha256", "catalog_sha256", "task_sha256", "base", "parent", "candidate", "receipt", "progression") if k in artifact}, evaluator=artifact["evaluator"],
                                cases=artifact["cases"], operation=result["operation"],
                                artifact_sha256=digest(encode(artifact)))

        if async_config:
            # Check capacity before creating a provider operation. Every launch
            # rechecks its exact assigned slot under the host-wide durable claim.
            checked_slots = False
            def check_async_launch(db, operation, role):
                nonlocal checked_slots
                if isinstance(adapters[role], Codex) and async_config["login_profile"] == "exclusive" and not checked_slots:
                    for slot in ((["mastermind"] if isinstance(adapters["mastermind"], Codex) else [])
                                 + ([f"worker-{i+1}" for i in range(async_config["workers"])]
                                    if isinstance(adapters["worker"], Codex) else [])):
                        launcher.check_slot(slot)
                    checked_slots = True
                readiness(role)(db, operation)
            if accepted_async:
                with campaign_db:
                    location=str(args.accepted_source.resolve())
                    campaign_db.execute("CREATE TABLE IF NOT EXISTS accepted_source_store (singleton INTEGER PRIMARY KEY CHECK(singleton=1),directory TEXT NOT NULL)")
                    campaign_db.execute("INSERT OR IGNORE INTO accepted_source_store VALUES(1,?)",(location,))
                    if campaign_db.execute("SELECT directory FROM accepted_source_store").fetchone()[0]!=location:
                        raise ValueError("campaign accepted source changed")
                commission["accepted_catalog_sha256"]=digest(encode(catalog))
            commission["async_policy_sha256"] = args.async_policy_sha256
            print(json.dumps(async_workers.run(
                campaign_db, scope_path, args.state, commission, catalog, async_config, roles, limit, plan,
                launch_check=check_async_launch,
                progression=Progression(args.accepted_source,campaign_id) if accepted_async else None,
                compact_recall=args.recall_evidence if args.compact_handoff else None)))
            return
        if args.continuation and scoped_prior and not report.get("pending_worker"):
            # A fresh directory cannot consume a completed predecessor a second time.
            with campaign_db:
                campaign_db.execute("CREATE TABLE IF NOT EXISTS serial_successors(predecessor TEXT PRIMARY KEY, state TEXT NOT NULL, trials INTEGER NOT NULL)")
                claim = (str(args.state.resolve()), trial_limit)
                campaign_db.execute("INSERT OR IGNORE INTO serial_successors VALUES(?,?,?)", (pin,*claim))
                saved = campaign_db.execute("SELECT state,trials FROM serial_successors WHERE predecessor=?", (pin,)).fetchone()
                if saved != claim:
                    from .waive_receipt import allows_replacement
                    if saved[0]==claim[0] or not allows_replacement(campaign_db,Path(saved[0])/"loop.db",args.continuation):
                        raise ValueError("predecessor already bound to another serial continuation or trial limit")
                    campaign_db.execute("UPDATE serial_successors SET state=?,trials=? WHERE predecessor=?", (*claim,pin))
        with closing(sqlite3.connect(args.state / "loop.db")) as db, db:
            # Keep pre-upgrade finished checkpoints replayable with their original
            # one-trial wording. The loop still verifies the full contract and hashes.
            if args.continuation and scoped_prior and trial_limit==1 and args.continuation_trials is None and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='loop_events'").fetchone():
                finished = db.execute("SELECT payload FROM loop_events WHERE kind='finished'").fetchone()
                if finished and "trial_limit" not in json.loads(finished[0]):
                    commission["bounds"] = commission["bounds"].replace("1 serial trials max","two serial experiments max")
                    commission["budget_reconciliation"] = commission["budget_reconciliation"].replace(
                        "up to 1 serial trials","one serial experiment")
            print(
                json.dumps(
                    run(
                        db,
                        commission,
                        menu,
                        None,
                        dispatch_selected,
                        task_dispatch=dispatch_selected,
                        worker_catalog=catalog, catalog_pin=args.worker_catalog_sha256,
                        predicted_dispatch=dispatch_selected if catalog or args.enable_worker_task == "jev-cli-arity" else None,
                        token_limit=limit,
                        campaign_db=campaign_db,
                        campaign_id=campaign_id,
                        emergency_max_calls=args.emergency_max_calls,
                        lookup=recall_delta if args.compact_handoff else None,
                        attach_lookup=attach_recall if args.compact_handoff else None,
                        checkpoint_packet=checkpoint if args.compact_handoff else None,
                        prepare_packet=(lambda packet: compact(packet,args.recall_evidence)) if args.compact_handoff else None,
                        launch_check=readiness("mastermind"),
                        observe_planner=(lambda packet, account: plan(packet, account, roles["mastermind"])) if args.role_config or custom_backend else plan,
                        max_trials=trial_limit, note_choices=("specify_build",),
                        max_calls=4 if args.resume_dec3 else 2,
                    ),
                    indent=2,
                )
            )


if __name__ == "__main__":
    main()
