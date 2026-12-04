"""Adapter for the operator-owned pinned Codex launcher, one fresh session per request."""

import json
import subprocess
from . import launcher, source_edits
from .bounded_loop import digest, encode
from .inference import Capabilities, Failure, Result, Usage
from .role_profiles import cli_args
from .token_usage import counts, exec_receipt


def planner_events(output):
    return [
        json.loads(line)
        for line in output.splitlines()
        if line.lstrip().startswith(b"{")
    ]


def usage(events, *, successful_exit=False):
    receipt = exec_receipt(events, successful_exit=successful_exit)
    raw = receipt.get("usage")
    if not isinstance(raw, dict):
        return Usage()
    # Codex emits default zero counters when no usage update arrived.
    data = {
        k: raw[k]
        for k in (
            "input_tokens",
            "output_tokens",
            "cached_input_tokens",
            "reasoning_output_tokens",
        )
        if k in raw
    }
    return Usage(receipt.get("thread"), data) if counts(data) is not None else Usage()


class Codex:
    capabilities = Capabilities(
        frozenset({"decision-json", "artifact-json"}),
        model_selection=True,
        effort_selection=True,
    )

    def __init__(self, slot=None):
        self.slot = slot

    def ready(self):
        launcher.probe()

    def infer(self, request, record_launch):
        route = ["plan"]
        if self.slot:
            route = (
                ["shared-plan"] if self.slot == "shared" else ["slot-plan", self.slot]
            )
        edits = request.role == "worker" and source_edits.enabled(request.context)
        context = source_edits.packet(request.context) if edits else request.context
        if edits:
            route.append("--source-edits-v1")
        profile = dict(requested_model=request.model, requested_effort=request.effort)
        try:
            proc = launcher.execute(
                [launcher.WRAPPER, *route, *cli_args(profile)],
                encode(context),
                record_launch,
                **(
                    {"timeout": request.timeout_seconds}
                    if request.timeout_seconds != 350
                    else {}
                ),
            )
        except subprocess.TimeoutExpired as exc:
            try:
                observed = usage(planner_events(exc.stdout or b""))
            except (ValueError, UnicodeDecodeError):
                observed = Usage()
            raise Failure("deadline", observed) from exc
        except OSError as exc:
            raise Failure("transport_failure") from exc
        try:
            events = planner_events(proc.stdout)
            observed = usage(events, successful_exit=proc.returncode == 0)
        except (ValueError, UnicodeDecodeError):
            raise Failure("invalid_provider_output") from None
        if proc.returncode:
            raise Failure("backend_exit", observed)
        try:
            message = [
                e["item"]["text"]
                for e in events
                if e.get("type") == "item.completed"
                and e["item"]["type"] == "agent_message"
            ][-1]
            if not any(e.get("type") == "turn.completed" for e in events):
                raise ValueError
            if edits and len(message.encode()) > source_edits.MAX_ENVELOPE:
                raise source_edits.Rejected("envelope_size")
            value = json.loads(message)
            if edits:
                proposal = value
                value = source_edits.apply(context, proposal)
                if getattr(record_launch, "worker_executor", None) == "k3s":
                    record_launch.scoped_edits = proposal
        except source_edits.Rejected as exc:
            raise Failure("invalid_output", observed, output_sha=digest(proc.stdout), subtype=str(exc)) from None
        except json.JSONDecodeError:
            raise Failure("invalid_output", observed, output_sha=digest(proc.stdout), subtype="malformed_json") from None
        except (AttributeError, KeyError, IndexError, TypeError, ValueError):
            raise Failure("invalid_output", observed, output_sha=digest(proc.stdout)) from None
        return Result(value, observed, digest(proc.stdout))


class SnapshotCodex(Codex):
    capabilities = Capabilities(frozenset({"artifact-json"}), workspace_modes=("none", "registered-source"),
                                model_selection=True, effort_selection=True)

    def infer(self, request, record_launch):
        if request.workspace == "none" or getattr(record_launch, "worker_executor", None) == "k3s":
            return super().infer(request, record_launch)
        from . import snapshot_run
        route = ["plan"] if not self.slot else (
            ["shared-plan"] if self.slot == "shared" else ["slot-plan", self.slot])
        return snapshot_run.execute(request, record_launch, route)
