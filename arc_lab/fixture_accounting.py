"""Trusted fixed fixture supervisor output, independent of the candidate log."""
from .token_usage import exec_receipt, counts


def resources(report, operation, pod_uid, exit_code):
    if (not isinstance(report, dict) or report.get("version") != 1 or report.get("fixture") is not True
            or report.get("operation") != operation or report.get("pod_uid") != pod_uid
            or report.get("container") != "worker" or report.get("exit") != exit_code):
        raise ValueError("fixture supervisor exit or identity mismatch")
    required=("wall_usec","child_user_usec","child_system_usec","child_maxrss_kib")
    optional=("container_cpu_usage_usec","container_cpu_throttled_usec","container_lifetime_memory_peak_bytes")
    samples={}
    for key in required+optional:
        value=report.get(key)
        if value is None and key in optional:
            samples[key]=None
        elif type(value) is int and value>=0:
            samples[key]=value
        else:
            raise ValueError("invalid supervisor resource measurement")
    return samples


def verify(report, operation, pod_uid):
    samples=resources(report, operation, pod_uid, 0)
    receipt=exec_receipt(report.get("events"),successful_exit=True)
    if not receipt.get("thread") or counts(receipt.get("usage")) is None:
        raise ValueError("fixture usage unavailable")
    return dict(operation=operation,pod_uid=pod_uid,container="worker",supervisor=samples,
                fixture_receipt=receipt)


def persist(directory, evidence):
    """Never clobber conflicting operation evidence; durable before teardown."""
    from .snapshot_run import checkpoint
    import json
    path=directory/("checkout-"+evidence["operation"]+".json")
    if path.exists():
        if json.loads(path.read_bytes()) != evidence: raise ValueError("conflicting fixture evidence")
    else:
        checkpoint(path,evidence)
    return path


def exit_diagnostic(report, operation, pod_uid, exit_code):
    if not isinstance(report, dict) or type(exit_code) is not int or any((
        report.get("version") != 1, report.get("fixture") is not True,
        report.get("operation") != operation, report.get("pod_uid") != pod_uid,
        report.get("container") != "worker", report.get("exit") != exit_code)):
        return None
    value = report.get("diagnostic")
    if not isinstance(value, dict) or set(value) != {"stage","stderr","tmp","checker_socket","issuer_listening"}:
        return None
    if (value["stage"] not in ("cli_exit","launch_missing","launch_permission","launch_other")
            or value["stderr"] not in ("empty","read_only_fs","permission_denied","missing_path","connection_refused","mcp_startup","initialization","unclassified")
            or value["tmp"] not in ("ready","tmp_unwritable")
            or any(type(value[k]) is not bool for k in ("checker_socket","issuer_listening"))):
        return None
    return value
