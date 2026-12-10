"""Local structural feasibility and budget checks before model requests."""

import hashlib
from defaults import PRESELECTION

from selection_helpers import merge, protected_ranges
from selection import removable_units, window_bytes, outgoing_calls
from parse_errors import SCOPES as PARSE_ERROR_SCOPES, assess as assess_parse_errors

REVISION = "contextpruner-preselection-v1"
DEFAULTS = PRESELECTION


def configuration(raw):
    result = dict(DEFAULTS)
    if raw is not None:
        if not isinstance(raw, dict) or set(raw) - set(DEFAULTS):
            raise ValueError("Invalid preselection settings")
        result.update(raw)
    if any(type(result[k]) is not bool for k in ["enabled", "allSeedCoverage"]):
        raise ValueError("Expected boolean preselection setting")
    if type(result["minRemovableTokens"]) is not int or result["minRemovableTokens"] < 0:
        raise ValueError("Invalid minimum removable tokens")
    if type(result["minRemovableUnits"]) is not int or result["minRemovableUnits"] < 1:
        raise ValueError("Invalid minimum removable units")
    if not result["enabled"]:
        raise ValueError("ContextPruner requires local preselection")
    if result["parseErrorScope"] not in PARSE_ERROR_SCOPES:
        raise ValueError("Invalid parse error scope")
    return result


def check(record, graph):
    policy = configuration(record.get("preselection"))
    audit = dict(revision=REVISION, policy=policy, selector_requests=0)

    def finish(reason, eligible=False):
        return dict(eligible=eligible, reason=reason, **audit)

    path, start, end = record["path"], record["start"], record["end"]
    data = graph.source_bytes(path)
    if hashlib.sha256(data).hexdigest() != record["source_sha256"]:
        return finish("snapshot_mismatch")
    info = graph.metadata["file_info"][path]
    if info.get("fallback"):
        return finish(info["fallback"])
    parse_scope = assess_parse_errors(
        info, graph.by_file[path], start, end, policy["parseErrorScope"]
    )
    if policy["parseErrorScope"] != "window":
        audit["parse_error_scope"] = parse_scope
    if parse_scope["blocked"]:
        return finish("entity_parse_error_in_window")
    parse_protected = set(parse_scope["protected_definition_ids"])
    if info["language"] == "python":
        from python_calls import ensure_resolved_calls

        ensure_resolved_calls(graph)
        if any(
            x["reason"] == "call_resolution_unavailable"
            for x in graph.metadata.get("call_resolution_limitations", [])
        ):
            return finish("call_resolution_unavailable")
    try:
        left, right = window_bytes(data, start, record["body_text"])
        windows = record.get("group_windows") or [
            dict(start=start, end=end, body_text=record["body_text"])
        ]
        spans = [window_bytes(data, w["start"], w["body_text"]) for w in windows]
    except ValueError as error:
        return finish(str(error))
    definitions = graph.by_file[path]
    complete = [t for t in definitions if left <= t["start_byte"] and t["end_byte"] <= right]
    candidates = [
        t for t in definitions if any(t["start_byte"] < b and t["end_byte"] > a for a, b in spans)
    ]
    if not candidates:
        return finish("no_source_definitions")
    units = [t for t in removable_units(complete) if t["id"] not in parse_protected]
    protected = protected_ranges(record)
    effective = removable_units(units, protected)
    residual = merge([[t["start"], t["end"]] for t in effective])
    lines = data.decode("utf8").splitlines(keepends=True)
    tokens = sum(graph.count("".join(lines[a - 1 : b])) for a, b in residual)
    audit.update(
        candidate_count=len(candidates),
        unit_count=len(units),
        effective_unit_count=len(effective),
        removable_ranges=residual,
        removable_tokens=tokens,
        protected_ranges=protected,
        token_estimate="merged removable definitions excluding protected structures; final marker/net-token guard remains",
    )
    if not units:
        return finish("no_removable_units")
    if not residual:
        return finish("protected_ranges_cover_all_units")
    # One removable definition leaves the selector a single choice: omit the only
    # complete definition or keep everything; the configured minimum controls this case.
    if len(effective) < policy["minRemovableUnits"]:
        return finish("below_min_removable_units")
    by_id = {t["id"]: t for t in definitions}

    def remaining(seed_ids):
        retained = [by_id[i] for i in outgoing_calls(graph, seed_ids)["node_ids"] if i in by_id]
        return [
            t
            for t in effective
            if not any(
                t["start_byte"] < other["end_byte"] and t["end_byte"] > other["start_byte"]
                for other in retained
            )
        ]

    # Exact proof: every legal nonempty seed choice retains every removable unit.
    if policy["allSeedCoverage"] and all(not remaining([t["id"]]) for t in candidates):
        return finish(
            "single_definition_window" if len(candidates) == 1 else "all_seed_choices_keep_all"
        )
    if tokens < policy["minRemovableTokens"]:
        return finish("below_min_removable_tokens")
    return finish("eligible", True)
