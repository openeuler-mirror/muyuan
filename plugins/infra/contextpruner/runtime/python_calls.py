"""File-local Python call resolution with explicit unresolved callsites."""

import ast
import io
import tokenize
from collections import defaultdict

from python_mro import Hierarchy

REVISION = "contextpruner-python-calls-v1"
CONDITIONAL_NODES = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.Try,
    ast.With,
    ast.AsyncWith,
    ast.Match,
) + ((ast.TryStar,) if hasattr(ast, "TryStar") else ())
COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def definition_name_positions(source):
    """Map AST declaration starts to name-token byte offsets, independent of ends."""
    lines = source.split("\n")
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line.encode("utf8")) + 1)

    def position(token):
        row, column = token.start
        return row, len(lines[row - 1][:column].encode("utf8"))

    tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    positions = {}
    for index, token in enumerate(tokens[:-1]):
        if token.type != tokenize.NAME or token.string not in ("def", "class"):
            continue
        name = tokens[index + 1]
        if name.type != tokenize.NAME:
            raise ValueError("Unmappable Python definition name")
        start = tokens[index - 1] if index and tokens[index - 1].string == "async" else token
        row, column = position(name)
        positions[position(start)] = offsets[row - 1] + column
    return positions


def header_expressions(node):
    header = [*node.decorator_list]
    if isinstance(node, ast.ClassDef):
        return header + [*node.bases, *[item.value for item in node.keywords]]
    header += [*node.args.defaults, *[x for x in node.args.kw_defaults if x]]
    header += [
        arg.annotation
        for arg in [
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
            node.args.vararg,
            node.args.kwarg,
        ]
        if arg and arg.annotation
    ]
    if node.returns:
        header.append(node.returns)
    return header


def comprehension_expressions(node, scope):
    # Python evaluates only the first iterable in the enclosing scope.
    for index, generator in enumerate(node.generators):
        yield generator.iter, scope if index == 0 else node
        for condition in generator.ifs:
            yield condition, node
    for expression in ([node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]):
        yield expression, node


def python_dependencies(graph, data):
    source = data.decode("utf8")
    tree = ast.parse(source)
    definitions = list(graph.graph.nodes.values())
    by_name = {tag["name_byte"]: tag for tag in definitions}
    names = definition_name_positions(source)
    parents, tags = {}, {}
    bindings = defaultdict(lambda: defaultdict(list))
    conditional = set()

    def bind(scope, name, value):
        bindings[scope][name].append(value)

    def index(node, scope, uncertain=False):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            tag = by_name.get(names.get((node.lineno, node.col_offset)))
            if tag is None:
                raise ValueError("Unmappable Python definition")
            tags[node] = tag
            parents[node] = scope
            bind(scope, node.name, node)
            if uncertain:
                conditional.add(node)
            for expression in header_expressions(node):
                index(expression, scope, uncertain)
            if hasattr(node, "args"):
                args = node.args
                for arg in [
                    *args.posonlyargs,
                    *args.args,
                    *args.kwonlyargs,
                    args.vararg,
                    args.kwarg,
                ]:
                    if arg:
                        bind(node, arg.arg, None)
            for child in node.body:
                index(child, node, uncertain)
            return
        if isinstance(node, COMPREHENSIONS):
            parents[node] = scope
            for generator in node.generators:
                index(generator.target, node, uncertain)
            for expression, expression_scope in comprehension_expressions(node, scope):
                index(expression, expression_scope, uncertain)
            return
        if isinstance(node, ast.NamedExpr):
            # Assignment expressions in comprehensions bind in the enclosing scope.
            target_scope = scope
            while isinstance(target_scope, COMPREHENSIONS):
                target_scope = parents[target_scope]
            index(node.target, target_scope, uncertain)
            index(node.value, scope, uncertain)
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bind(scope, node.id, None)
        # Pattern captures are string fields, not Name(Store) nodes.
        if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            bind(scope, node.name, None)
        if isinstance(node, ast.MatchMapping) and node.rest:
            bind(scope, node.rest, None)
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                name = alias.asname or (
                    alias.name.split(".")[0] if isinstance(node, ast.Import) else alias.name
                )
                bind(scope, name, None)
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            for name in node.names:
                bind(scope, name, None)
        if isinstance(node, ast.ExceptHandler) and node.name:
            bind(scope, node.name, None)
        if isinstance(node, ast.Lambda):
            # Lambda parameters have an independent scope. Keep their uses advisory.
            return
        nested_uncertain = uncertain or isinstance(node, CONDITIONAL_NODES)
        for child in ast.iter_child_nodes(node):
            index(child, scope, nested_uncertain)

    index(tree, tree)
    hierarchy = Hierarchy(graph.graph)
    classes = {
        tag["id"]: node for node, tag in tags.items() if tag and isinstance(node, ast.ClassDef)
    }
    limitations, invocations = [], []

    def lexical(name, scope):
        current = scope
        while current is not None:
            values = bindings[current].get(name, [])
            if values:
                candidate = values[0] if len(values) == 1 else None
                return candidate if candidate in tags and candidate not in conditional else None
            current = parents.get(current)
            while isinstance(current, ast.ClassDef):
                current = parents.get(current)
        return None

    def method(owner, name, skip_owner=False):
        tag = tags.get(owner)
        if not tag:
            return None
        order = hierarchy.order(tag["id"])
        if not order["complete"]:
            return None
        for cls in order["order"][1 if skip_owner else 0 :]:
            declaration = classes.get(cls)
            if declaration is None:
                continue
            values = bindings[declaration].get(name, [])
            if values:
                candidate = values[0] if len(values) == 1 else None
                return candidate if candidate in tags and candidate not in conditional else None
        return None

    def builtin_super(scope):
        current = scope
        while current is not None:
            if bindings[current].get("super"):
                return False
            current = parents.get(current)
            while isinstance(current, ast.ClassDef):
                current = parents.get(current)
        return True

    def reference(node, scope, owner):
        if isinstance(node, ast.Name):
            return lexical(node.id, scope), "lexical_unique"
        if not isinstance(node, ast.Attribute):
            return None, None
        receiver = node.value
        if isinstance(receiver, ast.Name):
            cls = lexical(receiver.id, scope)
            if isinstance(cls, ast.ClassDef):
                return method(cls, node.attr), "literal_class_c3"
        if (
            isinstance(receiver, ast.Call)
            and isinstance(receiver.func, ast.Name)
            and receiver.func.id == "super"
            and not receiver.args
            and not receiver.keywords
        ):
            cls = parents.get(owner)
            if isinstance(cls, ast.ClassDef) and builtin_super(scope):
                return method(cls, node.attr, True), "declared_class_super_c3"
        # Dynamic receivers are handled separately as declared-class advisory edges.
        return None, None

    def declared_method(owner, name, skip_owner=False, seen=frozenset()):
        """Use complete C3 or a literal single-base chain for advisory evidence."""
        tag = tags.get(owner)
        if not tag or owner in seen or owner in conditional:
            return None
        order = hierarchy.order(tag["id"])
        if order["complete"]:
            return method(owner, name, skip_owner)
        # A decorator/opaque ancestor can change runtime dispatch. Local declarations
        # still provide advisory evidence, without guessing a multiple-base order.
        if not skip_owner and name in bindings[owner]:
            values = bindings[owner][name]
            candidate = values[0] if len(values) == 1 else None
            return candidate if candidate in tags and candidate not in conditional else None
        bases = tag.get("python_structure", {}).get("bases", [])
        if len(bases) != 1 or bases[0].get("target") not in classes:
            return None
        return declared_method(classes[bases[0]["target"]], name, seen=seen | {owner})

    def advisory_reference(node, scope, owner):
        if not isinstance(node, ast.Attribute):
            return None, None
        receiver = node.value
        cls = parents.get(owner)
        if isinstance(receiver, ast.Name):
            literal = lexical(receiver.id, scope)
            if isinstance(literal, ast.ClassDef):
                return declared_method(literal, node.attr), "declared_literal_class"
            receiver_scope = scope
            while isinstance(receiver_scope, COMPREHENSIONS) and not bindings[receiver_scope].get(
                receiver.id
            ):
                receiver_scope = parents[receiver_scope]
            if (
                not isinstance(cls, ast.ClassDef)
                or receiver_scope is not owner
                or not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef))
            ):
                return None, None
            positional = [*owner.args.posonlyargs, *owner.args.args]
            decorators = {
                getattr(item, "id", getattr(item, "attr", None)) for item in owner.decorator_list
            }
            if (
                positional
                and receiver.id == positional[0].arg
                and "staticmethod" not in decorators
                and bindings[owner][receiver.id] == [None]
            ):
                return declared_method(cls, node.attr), "declared_receiver"
        if (
            isinstance(receiver, ast.Call)
            and isinstance(receiver.func, ast.Name)
            and receiver.func.id == "super"
            and not receiver.args
            and not receiver.keywords
            and isinstance(cls, ast.ClassDef)
            and builtin_super(scope)
        ):
            return declared_method(cls, node.attr, True), "declared_super"
        return None, None

    def invoke(target, node, owner, resolution):
        source, destination = tags.get(owner), tags.get(target)
        if source and destination:
            invocations.append(
                dict(
                    source=source["id"],
                    target=destination["id"],
                    resolution=resolution,
                    start=node.lineno,
                    end=node.end_lineno,
                    expression=ast.unparse(node.func),
                )
            )

    def visit(node, scope, owner):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            # Header expressions disappear with their definition; retain their owner.
            for expression in header_expressions(node):
                visit(expression, scope, node)
            for statement in node.body:
                visit(statement, node, node)
            return
        if isinstance(node, COMPREHENSIONS):
            for expression, expression_scope in comprehension_expressions(node, scope):
                visit(expression, expression_scope, owner)
            return
        if isinstance(node, ast.Lambda):
            limitations.append(
                dict(start=node.lineno, end=node.end_lineno, reason="expression_scope_not_resolved")
            )
            return
        if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
            # Preserve validation of referenced hierarchies, including fallback on invalid C3.
            reference(node, scope, owner)
        if isinstance(node, ast.Call):
            target, resolution = reference(node.func, scope, owner)
            if isinstance(target, ast.ClassDef):
                invoke(target, node, owner, "lexical_class_constructor")
                for name in ("__new__", "__init__"):
                    invoke(declared_method(target, name), node, owner, "declared_constructor")
            else:
                if target is None:
                    target, resolution = advisory_reference(node.func, scope, owner)
                invoke(target, node, owner, resolution)
                if target is None:
                    source = tags.get(owner)
                    limitations.append(
                        dict(
                            source=source["id"] if source else "@module",
                            start=node.lineno,
                            end=node.end_lineno,
                            reason="unresolved_call",
                            expression=ast.unparse(node.func),
                        )
                    )
        for child in ast.iter_child_nodes(node):
            visit(child, scope, owner)

    visit(tree, tree, None)
    return limitations, invocations


def ensure_resolved_calls(graph):
    """Resolve Python invoke edges once per immutable file snapshot."""
    if graph.metadata.get("call_resolution_revision") == REVISION:
        return
    try:
        limitations, invocations = python_dependencies(graph, graph.data)
    except (SyntaxError, ValueError, RecursionError, tokenize.TokenError) as error:
        limitations = [dict(reason="call_resolution_unavailable", error=type(error).__name__)]
        invocations = []
    for call in invocations:
        source, target = call["source"], call["target"]
        edge = graph.graph.get_edge_data(source, target, "invoke")
        if edge is None:
            graph.graph.add_edge(
                source,
                target,
                key="invoke",
                relation="invoke",
                resolution=call["resolution"],
                ambiguous=False,
                callsites=[],
            )
            edge = graph.graph[source][target]["invoke"]
        edge["callsites"].append(
            dict(
                path=graph.path,
                **{key: call[key] for key in ("start", "end", "expression", "resolution")}
            )
        )
    graph.metadata.update(
        call_resolution_revision=REVISION,
        call_resolution_limitations=limitations,
        resolved_call_sites=len(invocations),
        edges=graph.graph.number_of_edges(),
    )
