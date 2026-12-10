"""Parse-error scope for whole-definition deletion (ContextPruner).

'window' (conservative fallback): any blocking parser error that overlaps the
native window returns the complete original output.

'entity' (C/C++ only): a recovered tree-sitter error only protects the definitions it
can affect. Every definition whose line span overlaps an error span widened by one
line stays visible, together with its enclosing and enclosed definitions. Error lines
outside every definition stay visible anyway, because ContextPruner only omits complete
definitions. Errors of any other type, and every error in Python sources, keep the
window-wide fallback.

Typical case: Linux kernel macros that take a type argument, such as
rb_entry(p, struct rxrpc_call, node), container_of(...) or DEFINE_SEMAPHORE(...),
produce local ERROR regions or a MISSING declarator identifier; the surrounding
function_definition nodes keep their parsed boundaries.
"""

from defaults import PRESELECTION

SCOPES = ("window", "entity")
REVISION = "contextpruner-parse-errors-v1"
ENTITY_LANGUAGES = frozenset({"c", "cpp"})
# ERROR regions reported by cc_frontend.error_regions, functions without a resolvable
# declarator name, and MISSING named leaves that cannot move brace structure.
ENTITY_LOCAL_TYPES = frozenset(
    {
        "ERROR",
        "unsupported_function_declarator",
        "identifier",
        "type_identifier",
        "field_identifier",
        "primitive_type",
    }
)


def blocking_errors(info):
    return [error for error in info.get("errors", []) if error.get("blocks_selection", True)]


def overlaps(error, start, end):
    a, b = error["span"]
    return a <= end and b >= start


def contains(outer, inner):
    return outer["start_byte"] <= inner["start_byte"] and inner["end_byte"] <= outer["end_byte"]


def assess(info, definitions, start, end, scope=PRESELECTION["parseErrorScope"]):
    """Return whether the window is blocked and which definitions must stay visible."""
    if scope not in SCOPES:
        raise ValueError("Invalid parse error scope")
    errors = blocking_errors(info)
    in_window = [error for error in errors if overlaps(error, start, end)]
    result = dict(
        revision=REVISION,
        scope=scope,
        window_error_count=len(in_window),
        blocked=False,
        protected_definition_ids=[],
    )
    if (
        scope == "window"
        or info.get("language") not in ENTITY_LANGUAGES
        or any(error["type"] not in ENTITY_LOCAL_TYPES for error in in_window)
    ):
        if in_window:
            result.update(blocked=True, reason="entity_parse_error_in_window")
        return result
    # File-wide errors: a definition that is complete inside the window can still sit
    # next to an error just outside it. Each error affects its innermost overlapping
    # definitions; their ancestors and descendants share those node boundaries, while
    # siblings inside a common container keep their own parsed spans.
    direct = {}
    for error in errors:
        near = [
            tag
            for tag in definitions
            if error["span"][0] <= tag["end"] + 1 and error["span"][1] >= tag["start"] - 1
        ]
        for tag in near:
            if not any(other["id"] != tag["id"] and contains(tag, other) for other in near):
                direct[tag["id"]] = tag
    tainted = set(direct)
    tainted |= {
        tag["id"]
        for tag in definitions
        if any(contains(other, tag) or contains(tag, other) for other in direct.values())
    }
    result["protected_definition_ids"] = sorted(tainted)
    return result
