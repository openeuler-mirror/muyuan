"""File-local C/C++ structure and possible calls with advisory limitations.

Known possible targets remain graph edges. Unresolved calls are recorded for
inspection, using the same non-blocking uncertainty policy as Python retrieval.
"""

from collections import defaultdict
import re

from tree_sitter_languages import get_parser
from cc_frontend import name_node, CLASSES, syntax_tree

REVISION = "contextpruner-cc-structure-v1"
UNCERTAINTY_POLICY = "known-targets-with-advisory-limitations-v1"


def walk(node):
    yield node
    for child in node.named_children:
        yield from walk(child)


def text(node):
    return node.text.decode("utf8") if node is not None else ""


def literal(value):
    # Template arguments do not form part of a declaration's lookup spelling.
    depth, spelling = 0, []
    for char in value:
        if char == "<":
            depth += 1
        elif char == ">":
            depth -= 1
            if depth < 0:
                return None
        elif depth == 0:
            spelling.append(char)
    if depth:
        return None
    value = "".join(spelling)
    value = value.strip().lstrip("&").strip()
    return (
        value.lstrip(":")
        if re.fullmatch(r"(?:::)?[A-Za-z_]\w*(?:::[A-Za-z_]\w*)*", value)
        else None
    )


def macro_calls(definitions, language, repeated):
    """Resolve literal calls in same-file expression/statement macros."""
    calls = {}
    errors = {name: "conditional_macro_definition" for name in repeated}
    for name, definition in definitions.items():
        body, parameters, function_like = definition
        root = (
            get_parser(language)
            .parse(("void rg_macro_body() {\n" + body + ";\n}").encode())
            .root_node
        )
        calls[name] = []
        alias = literal(body) if not function_like else None
        if alias:
            calls[name].append(alias)
        if root.has_error or "#" in body:
            errors[name] = "unparsed_macro_body"
        for node in walk(root):
            if node.type != "call_expression":
                continue
            callee = node.child_by_field_name("function")
            if callee is None or callee.is_missing:
                errors[name] = "unparsed_macro_body"
                continue
            target = literal(text(callee))
            if callee.type not in ("identifier", "qualified_identifier") or target in parameters:
                errors[name] = "indirect_macro_call"
            elif target:
                calls[name].append(target)

    def expand(name, ancestors):
        if name in ancestors:
            return [], "recursive_macro_call"
        targets, reason = [], errors.get(name)
        for target in calls[name]:
            if target in definitions:
                nested, limitation = expand(target, ancestors | {name})
                targets.extend(nested)
                reason = reason or limitation
            else:
                targets.append(target)
        return list(dict.fromkeys(targets)), reason

    return {name: expand(name, set()) for name in definitions}


def annotate(tags, data, language):
    root, _ = syntax_tree(data, language)
    definitions = [t for t in tags if t["kind"] == "def"]
    functions = [t for t in definitions if t["category"] == "function"]
    classes = [t for t in definitions if t["category"] == "class"]
    by_byte = {t["name_byte"]: t for t in definitions}
    class_names = defaultdict(list)
    class_lookup = defaultdict(list)
    for cls in classes:
        class_names[cls["qualified"]].append(cls)
        class_lookup[literal(cls["qualified"])].append(cls)

    def owner(node):
        enclosed = [
            t
            for t in functions
            if t["start_byte"] <= node.start_byte and node.end_byte <= t["end_byte"]
        ]
        return min(enclosed, key=lambda t: t["end_byte"] - t["start_byte"], default=None)

    def class_for(name, scope=""):
        for prefix in [
            scope,
            *["::".join(scope.split("::")[:i]) for i in range(len(scope.split("::")) - 1, 0, -1)],
            "",
        ]:
            qualified = prefix + "::" + name if prefix else name
            if class_lookup.get(qualified):
                return class_lookup[qualified]
        return []

    def namespace_scope(node):
        names = []
        parent = node.parent
        while parent:
            if parent.type == "namespace_definition" and parent.child_by_field_name("name"):
                names.append(text(parent.child_by_field_name("name")))
            parent = parent.parent
        return "::".join(reversed(names))

    for fn in functions:
        scope = fn["qualified"].rsplit("::", 1)[0] if "::" in fn["qualified"] else ""
        owners = class_names.get(scope, [])
        fn["cc_structure"] = dict(
            revision=REVISION,
            scope=scope,
            owner=owners[0]["id"] if len(owners) == 1 else None,
            bindings={},
            unknown_calls=[],
        )
    for cls in classes:
        cls["cc_structure"] = dict(revision=REVISION, bases=[], unsupported=[])

    callbacks, unknown_callbacks = defaultdict(set), set()
    macros, imported_names, repeated_macros = {}, set(), set()
    namespace_aliases, global_bindings = {}, {}
    for node in walk(root):
        if node.type in CLASSES and node.child_by_field_name("body"):
            ident = node.child_by_field_name("name")
            tag = by_byte.get(ident.start_byte) if ident else None
            if tag is None:
                continue
            scope = tag["qualified"].rsplit("::", 1)[0] if "::" in tag["qualified"] else ""
            clause = next((c for c in node.named_children if c.type == "base_class_clause"), None)
            for base in clause.named_children if clause else []:
                if base.type in ("access_specifier", "virtual"):
                    continue
                spelling = literal(text(base))
                targets = class_for(spelling, scope) if spelling else []
                tag["cc_structure"]["bases"].append(
                    dict(
                        expression=text(base),
                        target=targets[0]["id"] if len(targets) == 1 else None,
                        status="resolved" if len(targets) == 1 else "unresolved",
                    )
                )
            # A type alias alone does not import/override a method. Unresolved
            # alias-based receivers and bases are reported at their actual use.
            if any(
                c.type == "using_declaration"
                for c in node.child_by_field_name("body").named_children
            ):
                tag["cc_structure"]["unsupported"].append("class_using_declaration")
        if node.type == "function_definition":
            ident = name_node(node.child_by_field_name("declarator"))
            tag = by_byte.get(ident.start_byte) if ident else None
            if tag is None:
                continue
            declarator = node.child_by_field_name("declarator")
            params = next(
                (
                    n.child_by_field_name("parameters")
                    for n in walk(declarator)
                    if n.type == "function_declarator"
                ),
                None,
            )
            ps = list(params.named_children) if params else []
            if len(ps) == 1 and text(ps[0]) == "void":
                ps = []
            body = node.child_by_field_name("body")
            header = text(node)[: body.start_byte - node.start_byte] if body else text(node)
            tag["cc_structure"].update(
                min_args=sum(
                    p.type != "optional_parameter_declaration" and p.type != "variadic_parameter"
                    for p in ps
                ),
                max_args=None if any("..." in text(p) for p in ps) else len(ps),
                signature=text(declarator),
                virtual=bool(re.search(r"\b(?:virtual|override)\b", header)),
            )
        if node.type in ("parameter_declaration", "optional_parameter_declaration", "declaration"):
            fn = owner(node)
            typ = text(node.child_by_field_name("type"))
            for child in node.children:
                if (
                    child not in node.named_children
                    or node.field_name_for_child(node.children.index(child)) != "declarator"
                ):
                    continue
                decl = (
                    child.child_by_field_name("declarator")
                    if child.type == "init_declarator"
                    else child
                )
                ident = name_node(decl)
                if ident is None:
                    continue
                if fn is None:
                    # A variable used as a callee is indirect even when its pointer type is a typedef.
                    direct_prototype = decl.type == "function_declarator" and "*" not in text(
                        decl.child_by_field_name("declarator")
                    )
                    if not direct_prototype:
                        scope = namespace_scope(node)
                        name = (scope + "::" if scope else "") + text(ident)
                        binding = dict(
                            type=None,
                            callable=True,
                            by_value=False,
                            target=(
                                literal(text(child.child_by_field_name("value")))
                                if child.type == "init_declarator"
                                else None
                            ),
                        )
                        global_bindings[name] = (
                            binding if name not in global_bindings else dict(binding, target=None)
                        )
                    continue
                typename = literal(re.sub(r"^(?:struct|class|union)\s+", "", typ)) or typ
                targets = class_for(typename, fn["cc_structure"]["scope"])
                binding = dict(
                    type=targets[0]["id"] if len(targets) == 1 else None,
                    line=node.start_point[0] + 1,
                    parameter=node.type
                    in ("parameter_declaration", "optional_parameter_declaration"),
                    callable=any(n.type == "function_declarator" for n in walk(decl)),
                    by_value="*" not in text(decl) and "&" not in text(decl),
                    target=(
                        literal(text(child.child_by_field_name("value")))
                        if child.type == "init_declarator"
                        else None
                    ),
                )
                # Multiple lexical bindings of the same spelling need block-scope analysis.
                if text(ident) in fn["cc_structure"]["bindings"]:
                    binding.update(type=None, target=None, ambiguous=True)
                fn["cc_structure"]["bindings"][text(ident)] = binding
        if node.type in ("initializer_pair", "assignment_expression"):
            left = (
                node.child_by_field_name("designator")
                if node.type == "initializer_pair"
                else node.child_by_field_name("left")
            )
            right = (
                node.child_by_field_name("value")
                if node.type == "initializer_pair"
                else node.child_by_field_name("right")
            )
            slot = text(left).split("->")[-1].split(".")[-1].strip()
            if re.fullmatch(r"[A-Za-z_]\w*", slot):
                value = literal(text(right))
                if value:
                    callbacks[slot].add(value)
                else:
                    unknown_callbacks.add(slot)
        if node.type in ("preproc_def", "preproc_function_def"):
            parameters = node.child_by_field_name("parameters")
            macro_name = text(node.child_by_field_name("name"))
            if macro_name in macros:
                repeated_macros.add(macro_name)
            macros[macro_name] = (
                text(node.child_by_field_name("value")),
                {text(child) for child in parameters.named_children} if parameters else set(),
                node.type == "preproc_function_def",
            )
        if node.type == "namespace_alias_definition":
            match = re.fullmatch(r"namespace\s+(\w+)\s*=\s*([\w:]+)\s*;", text(node).strip())
            if match:
                scope = namespace_scope(node)
                name = (scope + "::" if scope else "") + match[1]
                value = match[2].lstrip(":")
                namespace_aliases[name] = value if name not in namespace_aliases else None
        if node.type in ("using_declaration", "using_directive"):
            match = re.search(r"\busing\s+(namespace\s+)?([\w:]+)", text(node))
            if match:
                imported_names.add("*" if match[1] else match[2].split("::")[-1])

    macro_dependencies = macro_calls(macros, language, repeated_macros)
    refs = {t["name_byte"]: t for t in tags if t["kind"] == "ref"}
    for node in walk(root):
        if node.type != "call_expression":
            continue
        callee = node.child_by_field_name("function")
        arguments = node.child_by_field_name("arguments")
        if callee is None or arguments is None or callee.is_missing or arguments.is_missing:
            raise ValueError("Incomplete C/C++ call structure")
        ident = name_node(callee)
        # C++ casts appear as call expressions, but do not call a same-file function.
        if callee.type == "template_function" and text(callee.child_by_field_name("name")) in {
            "static_cast",
            "reinterpret_cast",
            "const_cast",
            "dynamic_cast",
        }:
            continue
        ref = refs.get(ident.start_byte) if ident else None
        if ref is None:
            continue
        fn = owner(node)
        if fn is None:
            continue
        arg = callee.child_by_field_name("argument") if callee.type == "field_expression" else None
        slot = (
            text(callee.child_by_field_name("field"))
            if callee.type == "field_expression"
            else text(ident)
        )
        kind = "identifier" if callee.type == "template_function" else callee.type
        spelling = literal(text(callee)) or text(callee)
        ref["cc_call"] = dict(
            owner=fn["id"],
            spelling=spelling,
            kind=kind,
            qualified=literal(text(callee)),
            receiver=text(arg),
            slot=slot,
            namespace_aliases=namespace_aliases,
            imported_names=sorted(imported_names),
            global_bindings=global_bindings,
            arguments=len(arguments.named_children),
            callback_targets=sorted(callbacks.get(slot, set())),
            callback_unknown=slot in unknown_callbacks,
            macro=macro_dependencies.get(text(ident)),
        )


def enrich(graph, tags):
    functions = [n for n, t in graph.nodes(data=True) if t["category"] == "function"]
    qualified = defaultdict(list)
    constructors = defaultdict(list)
    for ident in functions:
        qualified[graph.nodes[ident]["qualified"]].append(ident)
    for ident in functions:
        tag = graph.nodes[ident]
        owner = tag["cc_structure"]["owner"]
        if owner and tag["name"] == literal(graph.nodes[owner]["name"]):
            constructors[literal(graph.nodes[owner]["qualified"])].append(ident)
    for node, tag in graph.nodes(data=True):
        info = tag["cc_structure"]
        if tag["category"] == "class":
            for base in info["bases"]:
                if base["target"]:
                    graph.add_edge(
                        node,
                        base["target"],
                        key="inherit",
                        relation="inherit",
                        resolution="same_file_literal",
                    )
        elif info["owner"]:
            if not graph.has_edge(info["owner"], node, "contain"):
                graph.add_edge(
                    info["owner"],
                    node,
                    key="member",
                    relation="member",
                    resolution="qualified_owner",
                )

    def members(cls, name, seen=None):
        seen = set() if seen is None else set(seen)
        if cls in seen:
            return []
        seen.add(cls)
        direct = qualified.get(graph.nodes[cls]["qualified"] + "::" + name, [])
        if direct:
            return direct
        return sorted(
            {
                n
                for base in graph.nodes[cls]["cc_structure"]["bases"]
                if base["target"]
                for n in members(base["target"], name, seen)
            }
        )

    for ref in (t for t in tags if t.get("cc_call")):
        call = ref["cc_call"]
        caller = graph.nodes[call["owner"]]
        info = caller["cc_structure"]
        targets, reason = [], None
        if call["macro"] is not None:
            names, reason = call["macro"]
            resolution = "same_file_macro_body"
            scopes = info["scope"].split("::") if info["scope"] else []
            for name in names:
                spellings = ["::".join(scopes[:i] + [name]) for i in range(len(scopes), -1, -1)]
                targets.extend(
                    next((qualified[value] for value in spellings if qualified.get(value)), [])
                )
        elif call["kind"] == "qualified_identifier" and call["qualified"]:
            name = call["qualified"]
            scope = info["scope"]
            spellings = [name]
            first = name.split("::")[0]
            scopes = scope.split("::") if scope else []
            aliases = [
                x
                for i in range(len(scopes), -1, -1)
                for x in ["::".join(scopes[:i] + [first])]
                if x in call["namespace_aliases"]
            ]
            if aliases:
                value = call["namespace_aliases"][aliases[0]]
                if value:
                    name = value + name[len(first) :]
                    spellings = [name]
                else:
                    reason = "ambiguous_namespace_alias"
            if not call["spelling"].startswith("::"):
                scopes = scope.split("::") if scope else []
                spellings = ["::".join(scopes[:i] + [name]) for i in range(len(scopes), -1, -1)]
            targets = next((qualified[x] for x in dict.fromkeys(spellings) if qualified.get(x)), [])
            if not targets:
                targets = next(
                    (constructors[x] for x in dict.fromkeys(spellings) if constructors.get(x)), []
                )
            resolution = "qualified_name"
            if not targets:
                reason = "unresolved_qualified_call"
        elif call["kind"] == "field_expression":
            binding = info["bindings"].get(call["receiver"], {})
            cls = info["owner"] if call["receiver"] == "this" else binding.get("type")
            targets = members(cls, call["slot"]) if cls else []
            resolution = "local_receiver_type"
            if not targets and call["callback_targets"]:
                targets = [n for name in call["callback_targets"] for n in qualified.get(name, [])]
                resolution = "callback_assignment"
            if not targets or call["callback_unknown"]:
                reason = "unresolved_member_or_callback"
        elif call["kind"] == "identifier":
            binding = info["bindings"].get(call["spelling"])
            if binding is None:
                scopes = info["scope"].split("::") if info["scope"] else []
                names = [
                    "::".join(scopes[:i] + [call["spelling"]]) for i in range(len(scopes), -1, -1)
                ]
                binding = next(
                    (call["global_bindings"][n] for n in names if n in call["global_bindings"]),
                    None,
                )
            if binding:
                names = [binding["target"]] if binding.get("target") else []
                if names:
                    names += call["callback_targets"]
                targets = list(dict.fromkeys(n for name in names for n in qualified.get(name, [])))
                resolution = "local_function_pointer_assignment"
                if not targets or call["callback_unknown"]:
                    reason = "unresolved_indirect_call"
            else:
                targets = members(info["owner"], call["spelling"]) if info["owner"] else []
                if not targets:
                    scopes = info["scope"].split("::") if info["scope"] else []
                    spellings = [
                        "::".join(scopes[:i] + [call["spelling"]])
                        for i in range(len(scopes), -1, -1)
                    ]
                    targets = next((qualified[x] for x in spellings if qualified.get(x)), [])
                    if not targets:
                        targets = next(
                            (constructors[x] for x in spellings if constructors.get(x)), []
                        )
                resolution = "lexical_scope"
                if "*" in call["imported_names"] or call["spelling"] in call["imported_names"]:
                    reason = "using_import_call_not_resolved"
        else:
            reason = "unsupported_indirect_call_expression"
        if not targets and reason is None:
            reason = "unresolved_call"
        if call["arguments"] is None:
            reason = reason or "conditional_argument_count_unknown"
        arity = [
            n
            for n in targets
            if call["macro"] is not None
            or call["arguments"] is None
            or (
                graph.nodes[n]["cc_structure"].get("min_args", 0) <= call["arguments"]
                and (
                    graph.nodes[n]["cc_structure"].get("max_args") is None
                    or call["arguments"] <= graph.nodes[n]["cc_structure"]["max_args"]
                )
            )
        ]
        # Templates, macros and incomplete declarations make arity approximate.
        # Keep known targets with a limitation when none match; otherwise narrow them.
        if targets and not arity:
            reason = "unresolved_overload_arity"
        else:
            targets = arity
        if len(targets) > 1:
            reason = "ambiguous_local_call"
        # A declared virtual method can dispatch to local overrides through a base receiver.
        if any(graph.nodes[n]["cc_structure"].get("virtual") for n in targets):
            owners = {graph.nodes[n]["cc_structure"]["owner"] for n in targets}
            for candidate in functions:
                tag = graph.nodes[candidate]
                if tag["name"] != ref["name"] or candidate in targets:
                    continue
                parent = tag["cc_structure"]["owner"]
                todo = [parent] if parent else []
                visited = set()
                while todo:
                    cls = todo.pop()
                    if cls in visited:
                        continue
                    visited.add(cls)
                    if cls in owners:
                        targets.append(candidate)
                        reason = "ambiguous_virtual_dispatch"
                        break
                    todo.extend(
                        b["target"]
                        for b in graph.nodes[cls]["cc_structure"]["bases"]
                        if b["target"]
                    )
        for target in dict.fromkeys(targets):
            edge = graph.get_edge_data(call["owner"], target, "invoke")
            site = dict(path=ref["path"], start=ref["start"], name_byte=ref["name_byte"])
            if edge is None:
                graph.add_edge(
                    call["owner"],
                    target,
                    key="invoke",
                    relation="invoke",
                    resolution=resolution,
                    ambiguous=bool(reason),
                    callsites=[site],
                )
            else:
                edge["ambiguous"] = edge.get("ambiguous", False) or bool(reason)
                edge["callsites"].append(site)
        if reason:
            info["unknown_calls"].append(
                dict(
                    reason=reason,
                    spelling=call["spelling"],
                    line=ref["start"],
                    possible_targets=targets,
                )
            )

    # Object construction/destruction is an implicit call, absent from call_expression.
    # Add resolved constructor/destructor targets to the possible-call graph.
    for ident in functions:
        info = graph.nodes[ident]["cc_structure"]
        for name, binding in info["bindings"].items():
            cls = binding["type"]
            if not cls or not binding["by_value"]:
                continue
            cls_name = graph.nodes[cls]["name"]
            lifetime = qualified.get(
                graph.nodes[cls]["qualified"] + "::" + cls_name, []
            ) + qualified.get(graph.nodes[cls]["qualified"] + "::~" + cls_name, [])
            if binding.get("parameter"):
                # By-value arguments can invoke copy/move constructors and a
                # destructor, not every conversion/default constructor of the type.
                lifetime = [
                    n
                    for n in lifetime
                    if graph.nodes[n]["name"].startswith("~")
                    or re.search(
                        r"\(\s*(?:const\s+)?" + re.escape(cls_name) + r"\s*&&?",
                        graph.nodes[n]["cc_structure"].get("signature", ""),
                    )
                ]
            if lifetime:
                info["unknown_calls"].append(
                    dict(
                        reason="implicit_object_lifetime", spelling=name, possible_targets=lifetime
                    )
                )
                site = dict(path=graph.nodes[ident]["path"], start=binding["line"], expression=name)
                for target in lifetime:
                    existing = graph.get_edge_data(ident, target, "invoke")
                    if existing is None:
                        graph.add_edge(
                            ident,
                            target,
                            key="invoke",
                            relation="invoke",
                            resolution="possible_object_lifetime",
                            ambiguous=True,
                            callsites=[site],
                        )
                    else:
                        existing["ambiguous"] = True
                        existing["callsites"].append(site)
