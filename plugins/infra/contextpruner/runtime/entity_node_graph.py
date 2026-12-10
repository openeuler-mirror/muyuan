"""Complete-definition nodes and direct edges used by ContextPruner file snapshots."""

from collections import defaultdict
import networkx as nx


def contains(outer, inner):
    return (
        outer["path"] == inner["path"]
        and outer["id"] != inner["id"]
        and outer["start_byte"] <= inner["start_byte"]
        and inner["end_byte"] <= outer["end_byte"]
        and (outer["start_byte"], outer["end_byte"]) != (inner["start_byte"], inner["end_byte"])
    )


def isolated_lines(tag, data):
    """The shared renderer copies whole lines: never delete a neighbor/comment."""
    left = data.rfind(b"\n", 0, tag["start_byte"]) + 1
    right = data.find(b"\n", tag["end_byte"])
    if right < 0:
        right = len(data)
    return not data[left : tag["start_byte"]].strip() and not data[tag["end_byte"] : right].strip()


def definition_parents(definitions):
    stack, parents = [], {}
    for tag in sorted(definitions, key=lambda t: (t["start_byte"], -t["end_byte"], t["id"])):
        while stack and not contains(stack[-1], tag):
            stack.pop()
        if stack:
            parents[tag["id"]] = stack[-1]["id"]
        stack.append(tag)
    return parents


def organize(tags):
    graph = nx.MultiDiGraph()
    by_file = defaultdict(list)
    for tag in tags:
        if tag["kind"] == "def":
            graph.add_node(tag["id"], **tag)
            by_file[tag["path"]].append(tag)
    for definitions in by_file.values():
        for child, parent in definition_parents(definitions).items():
            graph.add_edge(parent, child, key="contain", relation="contain")
    return graph


class EntityNodeGraph:
    """Snapshot graph helpers; there is no disk/repository graph constructor."""

    def count(self, text):
        return len(self.tokenizer.encode(text, add_special_tokens=False).ids)
