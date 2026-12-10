"""Collect exact names and regex prefix completions from every question mention."""

from collections import defaultdict
import re


OWNER_METHOD_REVISION = "literal-python-owner-method-v1"
QUESTION_RESOLUTION_REVISION = "all-question-names-regex-prefix-v1"

# Complete only code-like mentions, including lowercase names explicitly marked
# by backticks or call syntax. Ordinary words still require exact matches.
SYMBOL = re.compile(r"~?[^\W\d]\w*(?:(?:\.|::)~?[^\W\d]\w*)*", re.UNICODE)


def symbol_mentions(question):
    for match in SYMBOL.finditer(question):
        left, right = match.span()
        value = match.group()
        before, after = question[:left], question[right:]
        code_like = (
            "_" in value
            or "." in value
            or "::" in value
            or re.search(r"[a-z0-9][A-Z]|[A-Z]{2}", value)
            or before.endswith("`")
            and after.startswith("`")
            or re.match(r"\s*\(", after)
        )
        if code_like and re.search(r"[^\W\d_]", value):
            yield match


def prefix_targets(value, definitions):
    """Literal regex over name components; a known owner is never discarded.

    get_group_by can match get_group_by_cols; A.get_group_by stays within A.
    User input is escaped, without spelling correction or substring matching.
    """
    parts = re.split(r"(\.|::)", value)
    pieces = []
    for i, part in enumerate(parts):
        if i % 2:
            pieces.append(re.escape(part))
        else:
            # Owners keep their spelling; only the final identifier is incomplete.
            pieces.append(re.escape(part) + (r"\w*" if i == len(parts) - 1 else ""))
    pattern = "^" + "".join(pieces) + "$"
    compiled = re.compile(pattern)
    field = "qualified" if len(parts) > 1 else "name"
    return {tag["id"]: tag for tag in definitions if compiled.fullmatch(tag[field])}, pattern


def question_path_spans(question, aliases):
    """Keep path components opaque while permitting catalog-like a/b symbol lists.

    A prefix distinguishes a list from a path; completion is done separately.
    Slash separates symbols only if every component names a catalog entry or
    its prefix. Explicit paths, URLs and file extensions remain opaque.
    """
    spans = []
    tokens = re.finditer(r"[\w.~:+\\-]*(?:/[\w.~:+\\-]+)+", question)
    file_suffix = re.compile(
        r"\.(?:py|pyi|pyw|c|cc|cpp|cxx|h|hh|hpp|hxx|js|mjs|ts|json|md|txt|toml|ya?ml)$", re.I
    )
    symbol = re.compile(r"~?[^\W\d]\w*(?:(?:\.|::)~?[^\W\d]\w*)*\Z")
    names = tuple(name for name in aliases if symbol.fullmatch(name))
    for match in tokens:
        token = match.group().rstrip(".")
        if token in aliases:  # Exact stable node IDs may themselves contain paths.
            continue
        explicit_path = (
            token.startswith(("/", "./", "../", "~/"))
            or "://" in token
            or bool(file_suffix.search(token))
        )
        parts = token.split("/")
        catalog_list = not explicit_path and all(
            symbol.fullmatch(part)
            and (part in aliases or len(part) >= 3 and any(name.startswith(part) for name in names))
            for part in parts
        )
        if not catalog_list:
            spans.append(match.span())
    return spans


def name_pattern(alias):
    # Slash is a delimiter only outside a path span; dotted/qualified suffixes
    # still cannot be mistaken for independent bare names.
    return r"(?<![\w:.~])" + re.escape(alias) + r"(?![\w:]|\.\w)"


def overlaps_path(match, paths):
    return any(match.start() < right and match.end() > left for left, right in paths)


def owner_method_mentions(question, definitions, *, path_spans=()):
    """Bind explicit possessive/of relations to literal Python catalog members.

    This does not infer ownership from two names merely occurring in a sentence,
    follow aliases/imports, or invent an inherited definition on a child class.
    """
    owners, functions = defaultdict(dict), defaultdict(dict)
    method_names = set()
    for tag in definitions:
        if tag.get("language") != "python":
            continue
        if tag["category"] == "class":
            for alias in {tag["name"], tag["qualified"]}:
                owners[alias][tag["id"]] = tag
        elif tag["category"] == "function":
            functions[tag["qualified"]][tag["id"]] = tag
            method_names.add(tag["name"])
    mentions = []
    member = r"`?(?P<member>[^\W\d]\w*)`?"
    for alias, matches in owners.items():
        owner = r"`?" + re.escape(alias) + r"`?"
        patterns = [
            r"(?<![\w:.~])" + owner + r"(?:['’]s\s+|\s*的\s*)" + member + r"(?![\w:]|\.\w)",
            r"(?<![\w:.~])"
            + member
            + r"(?:\s*\(\s*\))?(?:\s+method)?\s+of\s+(?:the\s+)?"
            + owner
            + r"(?![\w:]|\.\w)",
        ]
        for pattern in patterns:
            for match in re.finditer(pattern, question):
                if overlaps_path(match, path_spans):
                    continue
                name = match.group("member")
                if name not in method_names and name.endswith("方法"):
                    name = name[:-2]
                targets = {}
                for cls in matches.values():
                    targets.update(functions.get(cls["qualified"] + "." + name, {}))
                kind, regex_pattern = "exact", None
                if not targets:
                    # Explicit ownership makes this a code mention, even if its
                    # unqualified spelling would otherwise look like prose.
                    for cls in matches.values():
                        partial, _ = prefix_targets(
                            cls["qualified"] + "." + name,
                            [tag for tag in definitions if tag["category"] == "function"],
                        )
                        targets.update(partial)
                    if targets:
                        kind = "regex_prefix"
                        regex_pattern = "^" + re.escape(alias + "." + name) + r"\w*$"
                if not targets:
                    if name in method_names:
                        return [], dict(
                            reason="entity_not_found", unresolved_owner_method=alias + "." + name
                        )
                    continue
                # Consume the owner/method phrase as one qualified mention.
                # Its owner is a qualifier, not a separate seed; keep the question intact.
                mentions.append(
                    (match.start(), match.end(), alias + "." + name, targets, kind, regex_pattern)
                )
    return mentions, None


def collect_name_hints(record, definitions, complete):
    """Exact per-mention matching, followed by escaped regex prefix completion.

    Resolution is file-local over the full snapshot. Multiple exact matches are
    suggestions for the Selector, never a final selection. Window completeness
    constrains deletion, not which definitions may be suggested.
    """
    result = dict(
        source="none",
        seed_ids=[],
        matches=[],
        reason=None,
        multi_target_matches=[],
        regex_probes=[],
        unmatched_code_mentions=[],
        question_resolution_revision=QUESTION_RESOLUTION_REVISION,
    )
    result["owner_method_revision"] = OWNER_METHOD_REVISION
    complete_ids = {tag["id"] for tag in complete}
    question = record.get("question", "")
    aliases = defaultdict(dict)
    for tag in definitions:
        for field in ("id", "qualified", "name"):
            aliases[tag[field]][tag["id"]] = tag
    path_spans = question_path_spans(question, aliases)
    # Long qualified names / IDs consume their spans before bare-name matching.
    # In particular A.run must not also select B.run through its "run" suffix.
    spans = []
    mentions = []
    owned_spans = set()
    owned, error = owner_method_mentions(question, definitions, path_spans=path_spans)
    if error:
        result.update(error)
        return result
    mentions.extend(owned)
    owned_spans = {(a, b, alias) for a, b, alias, *_ in owned}
    for alias, by_id in aliases.items():
        pattern = name_pattern(alias)
        for match in re.finditer(pattern, question):
            if overlaps_path(match, path_spans):
                continue
            mentions.append((match.start(), match.end(), alias, by_id, "exact", None))
    question_ids = []

    def accept(left, right, alias, by_id, kind, regex_pattern, source):
        matched = list(by_id.values())
        if len(matched) > 1:
            result["multi_target_matches"].append(
                dict(source=source, input=alias, ids=sorted(by_id), match_kind=kind)
            )
        for tag in matched:
            question_ids.append(tag["id"])
            item = dict(
                source=source,
                input=alias,
                id=tag["id"],
                span=[left, right],
                complete_in_window=tag["id"] in complete_ids,
                match_kind=kind,
                matched_name=tag["qualified"],
            )
            if regex_pattern is not None:
                item["pattern"] = regex_pattern
            result["matches"].append(item)

    for left, right, alias, by_id, kind, regex_pattern in sorted(
        mentions, key=lambda m: (-(m[1] - m[0]), m[0], m[2])
    ):
        if any(left < b and right > a for a, b in spans):
            continue
        spans.append((left, right))
        source = "question_owner_method" if (left, right, alias) in owned_spans else "question"
        if kind == "regex_prefix":
            source += "_regex"
        accept(left, right, alias, by_id, kind, regex_pattern, source)

    # Complete each remaining code-like mention even when an exact class matched.
    # Keep the union of all matches without an arbitrary candidate-count cutoff.
    for match in symbol_mentions(question):
        left, right = match.span()
        if overlaps_path(match, path_spans) or any(left < b and right > a for a, b in spans):
            continue
        value = match.group()
        targets, pattern = prefix_targets(value, definitions)
        result["regex_probes"].append(
            dict(input=value, span=[left, right], pattern=pattern, ids=list(targets))
        )
        if not targets:
            result["unmatched_code_mentions"].append(dict(input=value, span=[left, right]))
            continue
        spans.append((left, right))
        accept(left, right, value, targets, "regex_prefix", pattern, "question_regex")
    # C++ questions commonly say "Type constructor and destructor" rather than
    # spelling "~Type". The owner and the lifecycle words must both be explicit.
    lifecycle = []
    if re.search(r"\b(?:constructor|ctor)\b|构造", question, re.I):
        lifecycle.append(False)
    if re.search(r"\b(?:destructor|dtor)\b|析构", question, re.I):
        lifecycle.append(True)
    for tag in definitions:
        parts = tag["qualified"].split("::")
        if len(parts) < 2:
            continue
        owner = parts[-2]
        is_destructor = tag["name"] == "~" + owner
        if not (tag["name"] == owner or is_destructor) or is_destructor not in lifecycle:
            continue
        owner_names = ("::".join(parts[:-1]), owner)
        owner_match = next(
            (
                name
                for name in owner_names
                if any(
                    not overlaps_path(match, path_spans)
                    for match in re.finditer(name_pattern(name), question)
                )
            ),
            None,
        )
        if owner_match is None:
            continue
        # Conditional definitions form multiple exact targets rather than an arbitrary winner.
        peers = [other for other in definitions if other["qualified"] == tag["qualified"]]
        if len(peers) > 1:
            result["multi_target_matches"].append(
                dict(
                    source="question_lifecycle",
                    input=tag["qualified"],
                    ids=[t["id"] for t in peers],
                )
            )
        question_ids.append(tag["id"])
        result["matches"].append(dict(source="question_lifecycle", input=owner_match, id=tag["id"]))
    result["seed_ids"] = list(dict.fromkeys(question_ids))
    result["source"] = "question" if question_ids else "none"
    return result
