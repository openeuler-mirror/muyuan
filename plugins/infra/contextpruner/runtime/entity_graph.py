"""Python complete definitions for ContextPruner file snapshots."""

from pathlib import Path
import warnings
from functools import lru_cache
from tree_sitter_languages import get_language, get_parser

warnings.filterwarnings(
    "ignore", message=r"Language\(path, name\) is deprecated", category=FutureWarning
)


@lru_cache(maxsize=1)
def query_text():
    return Path(__file__).with_name("python-query.scm").read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def definition_query():
    return get_language("python").query(query_text())


def span(node):
    return [node.start_point[0] + 1, node.end_point[0] + (1 if node.end_point[1] else 0)]


def parse_file(path, source):
    parser = get_parser("python")
    tree = parser.parse(source.encode())
    captures = definition_query().captures(tree.root_node)
    tags = []
    for node, label in captures:
        if not label.startswith("name."):
            continue
        name = node.text.decode()
        kind = "def"
        # Local definitions may intentionally shadow builtin names.
        category = "class" if label == "name.definition.class" else "function"
        parent = node.parent
        while parent.type not in ("class_definition", "function_definition"):
            parent = parent.parent
        raw_def = parent
        if parent.parent and parent.parent.type == "decorated_definition":
            parent = parent.parent
        start, end = span(parent)
        body = raw_def.child_by_field_name("body")
        header_end = max(start, body.start_point[0]) if body else start
        scopes = []
        p = raw_def.parent
        while p:
            if p.type in ("class_definition", "function_definition"):
                scope_name = p.child_by_field_name("name")
                if scope_name is None or scope_name.is_missing:
                    raise ValueError("Incomplete Python definition scope")
                scopes.append(scope_name.text.decode("utf-8"))
            p = p.parent
        qualified = ".".join(list(reversed(scopes)) + [name])
        tag = dict(
            id=f"{path}:{node.start_point[0]+1}:{node.start_point[1]}:{kind}:{name}",
            path=path,
            name=name,
            qualified=qualified,
            kind=kind,
            category=category,
            start=start,
            end=end,
            header_end=header_end,
        )
        tag.update(
            start_byte=parent.start_byte,
            end_byte=parent.end_byte,
            name_byte=node.start_byte,
            language="python",
        )
        tags.append(tag)
    # Tree-sitter can recover old syntax: record errors without throwing out complete files.
    errors = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            errors.append({"type": node.type, "span": span(node)})
        stack.extend(node.children)
    return tags, errors
