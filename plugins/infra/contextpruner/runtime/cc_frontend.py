"""Lexical C/C++ definitions for ContextPruner; no preprocessor or repository indexing."""

import bisect
from pathlib import Path
import re
from tree_sitter_languages import get_parser

CPP_SUFFIXES = {".cc", ".cpp", ".cxx", ".c++", ".hpp", ".hh", ".hxx", ".ipp", ".inl"}
SCOPES = {
    "namespace_definition",
    "linkage_specification",
    "class_specifier",
    "struct_specifier",
    "union_specifier",
}
CLASSES = {"class_specifier", "struct_specifier", "union_specifier"}


def syntax_tree(data, lang):
    """Parse original bytes; uncertainty is handled by entity error protection."""
    return get_parser(lang).parse(data).root_node, data


def span(node):
    return [node.start_point[0] + 1, node.end_point[0] + (1 if node.end_point[1] else 0)]


def language(path, header_language=None, *, data=None):
    path = Path(path)
    if path.suffix == ".py":
        return "python"
    if path.suffix == ".C" or path.suffix.lower() in CPP_SUFFIXES:
        return "cpp"
    if path.suffix == ".c":
        return "c"
    if path.suffix.lower() == ".h":
        if header_language:
            return header_language
        if data is not None:
            cpp_root, _ = syntax_tree(data, "cpp")
            cpp_syntax = {
                "namespace_definition",
                "template_declaration",
                "class_specifier",
                "reference_declarator",
                "operator_cast",
                "destructor_name",
                "base_class_clause",
                "qualified_identifier",
                "using_declaration",
                "alias_declaration",
                "template_type",
                "new_expression",
                "delete_expression",
                "lambda_expression",
                "linkage_specification",
                "access_specifier",
            }
            todo = [cpp_root]
            while todo:
                node = todo.pop()
                if node.type in cpp_syntax:
                    return "cpp"
                if (
                    node.type == "function_definition"
                    and node.parent is not None
                    and node.parent.type == "field_declaration_list"
                ):
                    return "cpp"
                todo.extend(node.named_children)
            # Common C/C++ header syntax uses the C frontend. Parse errors remain
            # attached to their source regions and are checked during selection.
            return "c"
        return None
    return None


def name_node(node):
    """Peel declarators without mistaking parameter names for function names."""
    if node is None:
        return None
    if node.type in {
        "identifier",
        "field_identifier",
        "type_identifier",
        "operator_name",
        "destructor_name",
    }:
        return node
    if node.type == "qualified_identifier":
        return name_node(node.child_by_field_name("name")) or node
    if node.type == "operator_cast":
        return node
    for field in ("declarator", "name", "field"):
        child = node.child_by_field_name(field)
        if child:
            return name_node(child)
    if node.type in {
        "parenthesized_declarator",
        "parenthesized_expression",
        "pointer_expression",
        "reference_declarator",
    }:
        return name_node(node.named_children[0]) if node.named_children else None
    return None


def parse_file(path, source, lang):
    encoded = source.encode("utf8")
    root, parse_view = syntax_tree(encoded, lang)
    definitions, references, errors = [], [], []
    newlines = [i for i, value in enumerate(encoded) if value == 10]

    def recovered_children(node):
        # tree-sitter can wrap an otherwise recovered translation unit in ERROR.
        # Keep local failures local: structured children are visited for their
        # own errors; unparsed tokens between them remain unsafe read regions.
        return [
            n
            for n in node.named_children
            if n.type
            in SCOPES
            | {
                "function_definition",
                "declaration",
                "type_definition",
                "comment",
                "template_declaration",
            }
            or n.type.startswith("preproc_")
        ]

    def error_regions(node):
        children = recovered_children(node)
        if not children:
            return [span(node)]
        boundaries = [node.start_byte]
        for child in children:
            ending = child.end_byte
            # A recovered struct/class may be a direct child of ERROR rather
            # than a declaration node. Its required semicolon is already part
            # of the definition span; do not report it as a separate failure.
            if child.type in CLASSES:
                punctuation = re.match(rb"[ \t]*;", parse_view[ending : node.end_byte])
                if punctuation:
                    ending += punctuation.end()
            boundaries.extend((child.start_byte, ending))
        boundaries.append(node.end_byte)
        regions = []
        for a, b in zip(boundaries[::2], boundaries[1::2]):
            part = parse_view[a:b]
            if part.strip():
                left = a + len(part) - len(part.lstrip())
                right = b - len(part) + len(part.rstrip()) - 1
                regions.append(
                    [
                        bisect.bisect_left(newlines, left) + 1,
                        bisect.bisect_left(newlines, right) + 1,
                    ]
                )
        return regions

    def wrap(node):
        while node.parent and node.parent.type in {"template_declaration", "attributed_statement"}:
            node = node.parent
        # Include typedef/variable declarators following an inline type body.
        if (
            node.type in CLASSES
            and node.parent
            and node.parent.type in {"declaration", "type_definition", "field_declaration"}
        ):
            node = node.parent
        return node

    def add_definition(node, ancestors):
        category = "class" if node.type in CLASSES else "function"
        ident = (
            node.child_by_field_name("name")
            if category == "class"
            else name_node(node.child_by_field_name("declarator"))
        )
        if ident is None:
            if category == "function":
                errors.append({"type": "unsupported_function_declarator", "span": span(wrap(node))})
            return False
        name = ident.text.decode("utf8")
        if ident.type == "operator_cast":
            cast_type = ident.child_by_field_name("type")
            if cast_type is None or cast_type.is_missing:
                raise ValueError("Incomplete C++ conversion operator")
            name = "operator " + cast_type.text.decode("utf8")
        qualified_node = ident
        while qualified_node.parent and qualified_node.parent.type == "qualified_identifier":
            qualified_node = qualified_node.parent
        qualified = qualified_node.text.decode("utf8") if ident.type != "operator_cast" else name
        prefix = [
            n.child_by_field_name("name").text.decode("utf8")
            for n in ancestors
            if n.type in SCOPES and n.child_by_field_name("name")
        ]
        scope = "::".join(prefix)
        if scope and not qualified.startswith("::") and not qualified.startswith(scope + "::"):
            qualified = scope + "::" + qualified
        whole = wrap(node)
        a, b = span(whole)
        beginning = whole.start_byte
        a = bisect.bisect_left(newlines, beginning) + 1
        # Class punctuation is part of the original declaration, not generated.
        if category == "class" and whole.end_byte < len(encoded):
            tail = encoded[whole.end_byte :]
            if re.match(rb"[ \t]*;", tail):
                b = max(b, whole.end_point[0] + 1)
        body = node.child_by_field_name("body")
        definitions.append(
            {
                "id": f"{path}:{ident.start_point[0]+1}:{ident.start_point[1]}:def:{name}",
                "path": path,
                "name": name,
                "qualified": qualified,
                "kind": "def",
                "category": category,
                "start": a,
                "end": b,
                "header_end": body.start_point[0] + 1 if body else a,
                "language": lang,
            }
        )
        ending = whole.end_byte
        if category == "class":
            punctuation = re.match(rb"[ \t]*;", encoded[ending:])
            if punctuation:
                ending += punctuation.end()
        definitions[-1].update(start_byte=beginning, end_byte=ending, name_byte=ident.start_byte)
        return True

    def visit(node, ancestors=()):
        if node.type == "ERROR":
            errors.extend(
                {
                    "type": "ERROR",
                    "span": r,
                    "blocks_selection": True,
                    "recovered_container": bool(recovered_children(node)),
                }
                for r in error_regions(node)
            )
        elif node.is_missing:
            errors.append(
                {"type": node.type, "span": [node.start_point[0] + 1, node.start_point[0] + 1]}
            )
        if node.type in CLASSES and node.child_by_field_name("body"):
            add_definition(node, ancestors)
        if node.type == "function_definition":
            add_definition(node, ancestors)
        if node.type == "call_expression":
            ident = name_node(node.child_by_field_name("function"))
            if ident:
                name = ident.text.decode("utf8")
                references.append(
                    {
                        "id": f"{path}:{ident.start_point[0]+1}:{ident.start_point[1]}:ref:{name}",
                        "path": path,
                        "name": name,
                        "qualified": name,
                        "kind": "ref",
                        "category": "function",
                        "start": ident.start_point[0] + 1,
                        "end": ident.start_point[0] + 1,
                        "header_end": None,
                        "language": lang,
                        "resolution": "approximate_name",
                    }
                )
                references[-1].update(
                    start_byte=ident.start_byte, end_byte=ident.end_byte, name_byte=ident.start_byte
                )
        for child in node.named_children:
            visit(child, (*ancestors, node))

    visit(root)
    # Deduplicate captures, but never merge overloaded or same-named definitions.
    tags = list({t["id"]: t for t in definitions + references}.values())
    return tags, errors
