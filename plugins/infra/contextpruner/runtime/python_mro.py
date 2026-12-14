"""C3 for statically complete local hierarchies; explicit boundaries otherwise."""

import builtins


class Hierarchy:
    def __init__(self, graph):
        self.graph = graph
        self.cache = {}
        self.active = set()

    @staticmethod
    def merge(sequences):
        sequences = [list(s) for s in sequences if s]
        result = []
        while sequences:
            head = next(
                (s[0] for s in sequences if all(s[0] not in other[1:] for other in sequences)), None
            )
            if head is None:
                raise ValueError("Inconsistent local C3 method order")
            result.append(head)
            sequences = [[x for x in s if x != head] for s in sequences]
            sequences = [s for s in sequences if s]
        return result

    def order(self, node):
        if node in self.cache:
            return self.cache[node]
        if node in self.active:
            raise ValueError("Cyclic local inheritance graph")
        self.active.add(node)
        try:
            info = self.graph.nodes[node].get("python_structure", {})
            complete = bool(info.get("supported")) and not info.get("declaration_only")
            limitations = []
            if info.get("declaration_only"):
                limitations.append(
                    dict(node=node, reason="opaque_decorator_or_conditional_declaration")
                )
            base_orders, direct = [], []
            for ref in info.get("bases", []):
                if ref.get("target") is not None:
                    target = ref["target"]
                    nested = self.order(target)
                    direct.append(target)
                    base_orders.append(nested["order"])
                    complete &= nested["complete"] and not ref.get("uncertain", False)
                    limitations.extend(nested["limitations"])
                elif ref["status"] == "builtin":
                    typ = getattr(builtins, ref["builtin"])
                    lineage = [
                        "@builtin:" + c.__module__ + "." + c.__qualname__ for c in typ.__mro__
                    ]
                    direct.append(lineage[0])
                    base_orders.append(lineage)
                else:
                    complete = False
                    marker = "@boundary:" + ref.get("external", ref["expression"])
                    direct.append(marker)
                    base_orders.append([marker])
                    limitations.append(
                        dict(
                            node=node,
                            reason=ref.get("reason", "unresolved_base"),
                            expression=ref["expression"],
                        )
                    )
            if len(set(direct)) != len(direct):
                raise ValueError("Duplicate literal base class")
            meta = info.get("metaclass")
            if meta and not (meta.get("status") == "builtin" and meta.get("builtin") == "type"):
                complete = False
                limitations.append(
                    dict(
                        node=node,
                        reason="custom_metaclass_mro_not_executed",
                        expression=meta["expression"],
                    )
                )
            if complete:
                order = (
                    [node] + self.merge(base_orders + [direct])
                    if direct
                    else [node, "@builtin:builtins.object"]
                )
            else:
                # This order is navigation only, never claimed to be the runtime MRO.
                order = list(dict.fromkeys([node] + [x for seq in base_orders for x in seq]))
            result = dict(order=order, complete=complete, limitations=limitations)
            self.cache[node] = result
            return result
        finally:
            self.active.remove(node)
