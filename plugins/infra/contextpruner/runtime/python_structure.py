"""File-local declaration graph with C3 and explicit opaque boundaries."""

from python_bindings import annotate as annotate_bindings

REVISION = "contextpruner-python-structure-v1"


def annotate(tags, data):
    annotate_bindings(tags, data, REVISION)


def edges(definitions):
    for tag in definitions:
        info = tag.get("python_structure", {})
        for relation, refs in [
            ("inherit", info.get("bases", [])),
            ("metaclass", [info.get("metaclass")]),
        ]:
            for ref in refs:
                if ref and ref.get("target") is not None:
                    yield tag["id"], ref["target"], relation, dict(
                        relation=relation,
                        resolution=ref.get("resolution", "same_file_literal"),
                        expression=ref["expression"],
                        ambiguous=ref.get("uncertain", False),
                        **({"base_index": ref["order"]} if relation == "inherit" else {})
                    )
