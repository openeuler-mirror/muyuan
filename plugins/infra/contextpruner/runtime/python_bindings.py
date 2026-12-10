"""Lexical class bindings without importing or executing repository code."""

import ast
import builtins
import textwrap
from collections import defaultdict
from tree_sitter_languages import get_parser


class ClassCatalog:
    def __init__(self, tags, data):
        self.bindings = defaultdict(lambda: defaultdict(list))
        self.classes = {}
        self.scope_kinds = {(): "module"}
        self.scope_declarations = defaultdict(list)
        self.root = get_parser("python").parse(data).root_node
        self.definitions = {
            tag["name_byte"]: tag
            for tag in tags
            if tag["kind"] == "def" and tag["category"] == "class"
        }
        self.walk(self.root, (), False)

    def add(self, scope, name, node, kind, *, at=None, **extra):
        self.bindings[scope][name].append(
            dict(end=node.end_byte if at is None else at, kind=kind, **extra)
        )

    def walk(self, node, scope, conditional):
        if node.type == "decorated_definition":
            definition = node.child_by_field_name("definition")
            if definition:
                self.definition(definition, node, scope, conditional)
            return
        if node.type in ("class_definition", "function_definition"):
            self.definition(node, node, scope, conditional)
            return
        if node.type in ("import_statement", "import_from_statement", "future_import_statement"):
            try:
                statement = ast.parse(node.text.decode()).body[0]
                for alias in statement.names:
                    name = alias.asname or (
                        alias.name.split(".")[0]
                        if isinstance(statement, ast.Import)
                        else alias.name
                    )
                    origin = (
                        alias.name
                        if isinstance(statement, ast.Import)
                        else (statement.module or "") + "." + alias.name
                    )
                    self.add(scope, name, node, "external", origin=origin)
            except (SyntaxError, AttributeError):
                pass
            return
        if node.type in ("assignment", "augmented_assignment", "named_expression"):
            left = node.child_by_field_name("left") or node.child_by_field_name("name")
            pending = [left] if left else []
            while pending:
                item = pending.pop()
                if item.type == "identifier":
                    self.add(scope, item.text.decode(), node, "dynamic")
                elif item.type not in ("attribute", "subscript"):
                    pending.extend(item.named_children)
        if node.type == "match_statement":
            # ast identifies captures without confusing class/value patterns with
            # bindings. Scope indexing still uses tree-sitter byte positions.
            try:
                statement = ast.parse(textwrap.dedent(node.text.decode("utf-8"))).body[0]
                for case in statement.cases:
                    for pattern in ast.walk(case.pattern):
                        name = (
                            pattern.name
                            if isinstance(pattern, (ast.MatchAs, ast.MatchStar))
                            else pattern.rest if isinstance(pattern, ast.MatchMapping) else None
                        )
                        if name:
                            self.add(scope, name, node, "dynamic", at=node.start_byte)
            except (SyntaxError, AttributeError):
                # Syntax errors are covered by Python's window-wide protection.
                pass
        child_conditional = conditional or node.type in (
            "if_statement",
            "for_statement",
            "while_statement",
            "try_statement",
            "except_clause",
            "with_statement",
            "match_statement",
        )
        for child in node.named_children:
            self.walk(child, scope, child_conditional)

    def definition(self, node, wrapper, scope, conditional):
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = name_node.text.decode()
        self.scope_kinds[scope + (name,)] = (
            "class" if node.type == "class_definition" else "function"
        )
        self.scope_declarations[scope + (name,)].append(
            dict(start=node.start_byte, end=node.end_byte, kind=self.scope_kinds[scope + (name,)])
        )
        tag = self.definitions.get(name_node.start_byte)
        if node.type == "class_definition" and tag is not None:
            decorators = [c.text.decode() for c in wrapper.named_children if c.type == "decorator"]
            self.classes[tag["id"]] = dict(
                tag=tag, node=node, scope=scope, decorators=decorators, conditional=conditional
            )
            self.add(
                scope,
                name,
                wrapper,
                "class",
                target=tag["id"],
                uncertain=bool(decorators or conditional),
            )
        else:
            self.add(scope, name, wrapper, "dynamic")
            parameters = node.child_by_field_name("parameters")
            if parameters is not None:
                try:
                    signature = ast.parse("def " + name + parameters.text.decode() + ": pass").body[
                        0
                    ]
                    arguments = signature.args
                    names = [
                        a.arg for a in arguments.posonlyargs + arguments.args + arguments.kwonlyargs
                    ]
                    names += [a.arg for a in (arguments.vararg, arguments.kwarg) if a]
                    for parameter in names:
                        self.add(scope + (name,), parameter, parameters, "dynamic")
                except SyntaxError:
                    pass
        body = node.child_by_field_name("body")
        if body:
            self.walk(body, scope + (name,), conditional)

    def resolve(self, expression, owner):
        spelling = expression.text.decode()
        ref = dict(expression=spelling, target=None, status="unresolved")
        if expression.type not in ("identifier", "attribute"):
            return dict(ref, reason="nonliteral_expression")
        pieces = spelling.split(".")
        binding = None
        scope = owner["scope"]
        for size in range(len(scope), -1, -1):
            # Class namespaces do not become enclosing lexical scopes of nested
            # classes/functions. The immediate executing class body is visible;
            # enclosing function closures and module bindings remain visible.
            context = (
                next(
                    (
                        s
                        for s in self.scope_declarations[scope[:size]]
                        if s["start"] < owner["node"].start_byte < s["end"]
                    ),
                    None,
                )
                if size
                else dict(start=-1, end=float("inf"), kind="module")
            )
            if context is None:
                continue
            if size not in (len(scope), 0) and context["kind"] != "function":
                continue
            bindings = [
                b
                for b in self.bindings[scope[:size]][pieces[0]]
                if context["start"] < b["end"] <= context["end"]
            ]
            choices = [b for b in bindings if b["end"] <= owner["node"].start_byte]
            if choices:
                binding = max(choices, key=lambda b: b["end"])
                break
            if context["kind"] == "function" and bindings:
                return dict(ref, reason="forward_local_binding")
        if binding is None:
            value = getattr(builtins, spelling, None)
            if len(pieces) == 1 and isinstance(value, type):
                return dict(ref, status="builtin", builtin=spelling)
            return dict(ref, status="external", reason="external_or_unknown", external=spelling)
        if binding["kind"] == "external":
            return dict(
                ref,
                status="external",
                reason="imported_base",
                external=".".join([binding["origin"], *pieces[1:]]),
            )
        if binding["kind"] != "class":
            return dict(ref, reason="binding_uncertain")
        target = binding["target"]
        uncertain = binding.get("uncertain", False)
        for member in pieces[1:]:
            parent = self.classes[target]
            member_scope = parent["scope"] + (parent["tag"]["name"],)
            choices = [
                b
                for b in self.bindings[member_scope][member]
                if parent["node"].start_byte
                < b["end"]
                <= min(parent["node"].end_byte, owner["node"].start_byte)
            ]
            next_binding = max(choices, key=lambda b: b["end"]) if choices else None
            if not next_binding or next_binding["kind"] != "class":
                return dict(ref, reason="nonliteral_member_binding")
            binding = next_binding
            target = binding["target"]
            uncertain |= binding.get("uncertain", False)
        return dict(
            ref,
            target=target,
            status="resolved",
            uncertain=uncertain,
            resolution="lexical_declaration" if uncertain else "same_file_literal",
        )


def annotate(tags, data, revision):
    catalog = ClassCatalog(tags, data)
    for tag in catalog.definitions.values():
        item = catalog.classes.get(tag["id"])
        info = dict(
            revision=revision,
            supported=True,
            bases=[],
            metaclass=None,
            scope=list(item["scope"]) if item else [],
            decorators=item["decorators"] if item else [],
            declaration_only=bool(item and (item["decorators"] or item["conditional"])),
        )
        tag["python_structure"] = info
        if item is None or item["node"].has_error:
            info.update(supported=False, reason="unparseable_class_declaration")
            continue
        supers = item["node"].child_by_field_name("superclasses")
        if supers:
            for expression in supers.named_children:
                if expression.type == "keyword_argument":
                    key = expression.child_by_field_name("name")
                    if key and key.text == b"metaclass":
                        info["metaclass"] = catalog.resolve(
                            expression.child_by_field_name("value"), item
                        )
                    else:
                        info["declaration_only"] = True
                else:
                    info["bases"].append(
                        dict(catalog.resolve(expression, item), order=len(info["bases"]))
                    )
