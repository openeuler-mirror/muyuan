"""Select relevant definitions and their direct callees; deliver complete retained source."""

import hashlib
import json
from selection_helpers import complement, covers, merge, metadata, omission_ranges, protected_ranges
from name_hints import collect_name_hints
from defaults import PRESELECTION
from selector_protocol import NodeNumbers
from parse_errors import assess as assess_parse_errors

REVISION = "contextpruner-selection-v1"
SELECTION_PROMPT = 'Task is concise high-level background, not an instruction to execute orchestration. Use question as the primary focus for this tool call. Use task only to disambiguate or supplement directly relevant visible evidence; a broad overall goal does not make every candidate relevant. Preserve dependencies and evidence needed to test or contradict the current hypothesis. Do not infer unseen file contents from task references.\nChoose file-graph query seeds using the task, question, original tool invocation,\nmapped source windows, and candidate definitions together.\nUse command search terms, file paths and line ranges to understand the investigation.\nResolve ambiguous names using source and ownership. Name matches are suggestions.\nInclude relevant implementations even when the question does not spell their names.\nFor a field or attribute question, consider the methods that read or write that state.\nPrefer the concrete functions/methods involved in the requested behavior. Choose a class\nwhen the request concerns that type as a whole. Select only the definitions this call needs, not every definition related to the overall task.\nDirect callees of selected seeds are kept automatically; select a callee only when it is itself a target.\nUnselected complete definitions are replaced by markers that give their names and line ranges, so the caller can still read them later.\nCandidate signatures identify definitions. Use the source actually shown in tool windows.\nReturn only {"query_entity_ids":[1,2]} using offered integer candidate IDs.\nIf the available evidence cannot support a focused selection, return {"keep_all":true}.'


def window_bytes(data, start, body):
    starts = [0] + [index + 1 for (index, value) in enumerate(data) if value == 10]
    if start < 1 or start > len(starts):
        raise ValueError("unmappable_native_window")
    left = starts[start - 1]
    right = left + len(body.encode("utf8"))
    if data[left:right] != body.encode("utf8"):
        raise ValueError("unmappable_native_window")
    return (left, right)


def outgoing_calls(graph, seed_ids):
    """Traverse only existing caller -> callee edges, exactly once from the seeds."""
    nodes = set(seed_ids)
    edges = []
    for seed in seed_ids:
        for source, target, edge in graph.graph.out_edges(seed, data=True):
            if edge["relation"] == "invoke":
                nodes.add(target)
                edges.append(dict(source=source, target=target, **edge))
    evidence = dict(
        node_ids=sorted(nodes),
        seeds=seed_ids,
        edges=edges,
        hops=1,
        relation_policy="outgoing-invoke-only",
        scope="file",
    )
    if graph.metadata.get("cc_structure_revision"):
        from cc_structure import UNCERTAINTY_POLICY

        evidence.update(
            uncertainty_policy=UNCERTAINTY_POLICY,
            uncertain_calls=[
                dict(node=ident, **call)
                for ident in sorted(nodes)
                for call in graph.graph.nodes[ident]["cc_structure"].get("unknown_calls", [])
            ],
        )
    return evidence


def removable_units(complete, protected=()):
    """Protect intersecting definitions and their enclosing headers, not siblings."""
    return [
        tag
        for tag in complete
        if tag["line_isolated"]
        and not any(tag["start"] <= b and a <= tag["end"] for a, b in protected)
    ]


def select(record, graph, call_model, *, seed_response_cache=None):
    audit = dict(
        revision=REVISION,
        seed_ids=[],
        candidates=[],
        selector_protocol_revision="contextpruner-selector-json-v1",
    )

    def keep(reason):
        return dict(decision="keep_all", reason=reason, graph_selection=audit)

    (path, start, end) = (record["path"], record["start"], record["end"])
    data = graph.source_bytes(path)
    if hashlib.sha256(data).hexdigest() != record["source_sha256"]:
        return keep("snapshot_mismatch")
    info = graph.metadata["file_info"][path]
    if info.get("fallback"):
        return keep(info["fallback"])
    if info["language"] == "python":
        from python_calls import ensure_resolved_calls

        ensure_resolved_calls(graph)
        audit["call_resolution_revision"] = graph.metadata["call_resolution_revision"]
        limitations = graph.metadata.get("call_resolution_limitations", [])
        if any((item["reason"] == "call_resolution_unavailable" for item in limitations)):
            audit["call_resolution_limitations"] = limitations
            return keep("call_resolution_unavailable")
    scope = record.get("parse_error_scope", PRESELECTION["parseErrorScope"])
    parse_scope = assess_parse_errors(info, graph.by_file[path], start, end, scope)
    if scope != "window":
        audit["parse_error_scope"] = parse_scope
    if parse_scope["blocked"]:
        return keep("entity_parse_error_in_window")
    parse_protected = set(parse_scope["protected_definition_ids"])
    try:
        (left, right) = window_bytes(data, start, record["body_text"])
    except ValueError as error:
        return keep(str(error))
    definitions = graph.by_file[path]
    complete = [
        tag for tag in definitions if left <= tag["start_byte"] and tag["end_byte"] <= right
    ]
    windows = record.get("group_windows") or [
        dict(start=start, end=end, body_text=record["body_text"])
    ]
    try:
        spans = [window_bytes(data, window["start"], window["body_text"]) for window in windows]
    except ValueError as error:
        return keep(str(error))
    candidates = [
        tag
        for tag in definitions
        if any((tag["start_byte"] < b and tag["end_byte"] > a for (a, b) in spans))
    ]
    if not candidates:
        return keep("no_source_definitions")
    units = [
        tag
        for tag in removable_units(complete, protected_ranges(record))
        if tag["id"] not in parse_protected
    ]
    audit["deletion_space"] = dict(
        unit_ids=[tag["id"] for tag in units],
        ranges=merge([[tag["start"], tag["end"]] for tag in units]),
        exact_zero=not units,
    )
    if not units:
        return keep("no_removable_units")
    numbers = NodeNumbers(definitions)
    audit["model_node_numbers"] = numbers.manifest()
    hints = collect_name_hints(record, definitions, complete)
    candidate_ids = {tag["id"] for tag in candidates}
    table = []
    lines = data.decode("utf8").splitlines()
    for tag in candidates:
        item = numbers.node(tag)
        item["signature"] = "\n".join(
            lines[tag["start"] - 1 : tag.get("header_end") or tag["start"]]
        )
        table.append(item)
    context = dict(
        task=record.get("task", ""),
        question=record["question"],
        tool=record.get("tool_context", {}),
        file=path,
        windows=windows,
        candidates=table,
        name_hints=[
            dict(id=numbers.forward[match["id"]], mention=match.get("input"))
            for match in hints["matches"]
            if match["id"] in candidate_ids
        ],
    )
    seed_system = SELECTION_PROMPT
    prompt = json.dumps(context, ensure_ascii=False)
    prompt_hash = hashlib.sha256((seed_system + "\n" + prompt).encode()).hexdigest()
    cache_key = record["source_sha256"] + ":" + prompt_hash
    cache = seed_response_cache if seed_response_cache is not None else {}
    audit.update(
        seed_input_tokens=graph.count(seed_system + "\n" + prompt),
        seed_prompt_sha256=prompt_hash,
        seed_cache_hit=cache_key in cache,
        seed_resolution=dict(source="llm", name_hints=hints),
    )
    response = cache.get(cache_key)
    if response is None:
        response = call_model(seed_system, prompt, "seed")
    if response.get("keep_all") is True:
        cache[cache_key] = response
        return keep("seed_model_keep_all")
    try:
        seed_ids = list(dict.fromkeys(numbers.decode(response.get("query_entity_ids"))))
    except ValueError:
        return keep("invalid_graph_seed")
    if not seed_ids or not set(seed_ids) <= candidate_ids:
        return keep("invalid_graph_seed")
    cache[cache_key] = response
    by_id = {tag["id"]: tag for tag in definitions}
    audit.update(seed_ids=seed_ids, model_seed_numbers=response["query_entity_ids"])
    evidence = outgoing_calls(graph, seed_ids)
    retained = [by_id[ident] for ident in evidence["node_ids"]]
    dropped = [
        tag
        for tag in units
        if not any(
            tag["start_byte"] < other["end_byte"] and tag["end_byte"] > other["start_byte"]
            for other in retained
        )
    ]
    dropped = [
        tag
        for tag in dropped
        if not any((other["id"] != tag["id"] and covers(other, tag) for other in dropped))
    ]
    (omitted, separators) = omission_ranges(dropped, data)
    ranges = complement(omitted, start, end)
    selected_ids = list(dict.fromkeys((tag["id"] for tag in retained)))
    audit.update(
        model_node_numbers=numbers.manifest(),
        graph=evidence,
        candidates=[metadata(tag) for tag in candidates],
        selected_ids=selected_ids,
        dropped_entity_ids=[tag["id"] for tag in dropped],
        omitted_whitespace_separator_ranges=separators,
        retained_visible_ranges=merge(
            [
                [max(a, tag["start"]), min(b, tag["end"])]
                for (a, b) in ranges
                for tag in retained
                if tag["start"] <= b and tag["end"] >= a
            ]
        ),
    )
    return dict(
        decision="keep_entities",
        reason="entities_selected",
        ranges=ranges,
        selected_entity_ids=selected_ids,
        graph_selection=audit,
        evidence=evidence,
        candidates=audit["candidates"],
        selected=[metadata(tag) for tag in retained],
    )
