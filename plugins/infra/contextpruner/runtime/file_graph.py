"""Lazily build a file-local declaration graph from the native snapshot.

No repository traversal, imports of target code, or cross-file name resolution.
Python inheritance uses local C3 or explicit opaque boundaries; C/C++ relations also stay within the captured file.
"""

import base64
from collections import defaultdict, OrderedDict
import hashlib
import importlib.metadata
import json
from pathlib import Path, PurePosixPath
import time

import cc_frontend
from audit import write_json
import entity_graph
from entity_node_graph import EntityNodeGraph, isolated_lines, organize
from selection import select as graph_select

PROFILE = "contextpruner-file-graph-v1"
SELECTION_REVISION = "contextpruner-selection-v1"
FILE_STRUCTURE_REVISION = "contextpruner-file-structure-v1"
HERE = Path(__file__).resolve().parent


def prepare(root, index, header_language=None, *, profile=PROFILE):
    """Freeze parser identity only; no source files are discovered or parsed."""
    index = Path(index)
    if profile != PROFILE:
        raise ValueError("Unknown file graph profile")
    sources = [
        "file_graph.py",
        "entity_node_graph.py",
        "entity_graph.py",
        "cc_frontend.py",
        "cc_structure.py",
        "selection_helpers.py",
        "name_hints.py",
        "selection.py",
        "python_calls.py",
    ]
    sources += [
        "python_structure.py",
        "python_bindings.py",
        "python_mro.py",
        "selector_protocol.py",
        "preselection.py",
        "parse_errors.py",
        "defaults.py",
        "audit.py",
        "../config/defaults.json",
    ]
    expected = dict(
        schema=1,
        root=str(Path(root).resolve()),
        profile=profile,
        header_language=header_language,
        parser_versions={
            name: importlib.metadata.version(name)
            for name in ("tree-sitter", "tree-sitter-languages")
        },
        source_sha256={
            name: hashlib.sha256((HERE / name).read_bytes()).hexdigest() for name in sources
        },
        query_sha256=hashlib.sha256(entity_graph.query_text().encode()).hexdigest(),
    )
    provenance = index / "adapter-provenance.json"
    # Index files are diagnostics only; graphs always come from native snapshots.
    # A partial or stale audit file must not become a prerequisite for pruning.
    write_json(provenance, expected)
    return dict(
        selection_profile=profile,
        selection_revision=SELECTION_REVISION,
        graph_scope="file",
        graph_schema="complete-definition-nodes-v1",
        graph_preparation="deferred-until-read",
        files=0,
        nodes=0,
        edges=0,
        header_language=header_language,
        parser_versions=expected["parser_versions"],
        file_structure_revision=FILE_STRUCTURE_REVISION,
        graph_lifecycle="snapshot-before-read",
        backend=profile,
    )


class FileSnapshotGraph(EntityNodeGraph):
    def __init__(self, path, data, tokenizer=None, header_language=None):
        started = time.monotonic()
        name = PurePosixPath(path)
        if name.is_absolute() or ".." in name.parts or name.as_posix() != path or path == ".":
            raise ValueError("Invalid snapshot path")
        self.tokenizer = tokenizer
        self.path, self.data = path, data
        lang = cc_frontend.language(path, header_language, data=data)
        tags, info = [], dict(language=lang, errors=[])
        if lang is None:
            info["fallback"] = (
                "ambiguous_header_language" if name.suffix.lower() == ".h" else "unsupported_source"
            )
        else:
            try:
                source = data.decode("utf8")
                if lang == "python":
                    tags, errors = entity_graph.parse_file(path, source)
                    from python_structure import annotate

                    annotate(tags, data)
                else:
                    tags, errors = cc_frontend.parse_file(path, source, lang)
                    from cc_structure import annotate

                    annotate(tags, data, lang)
                definitions = [tag for tag in tags if tag["kind"] == "def"]
                for tag in definitions:
                    tag["line_isolated"] = isolated_lines(tag, data)
                info["errors"] = errors
            except (UnicodeDecodeError, ValueError, RuntimeError) as error:
                tags = []
                info.update(fallback="unsupported_source", error=type(error).__name__)
        self.graph = organize(tags)
        if lang == "python":
            from python_structure import edges

            for left, right, relation, attributes in edges(tags):
                self.graph.add_edge(left, right, key=relation, **attributes)
        elif lang in ("c", "cpp") and tags:
            from cc_structure import enrich

            enrich(self.graph, tags)
        self.by_file = defaultdict(list)
        for _, tag in self.graph.nodes(data=True):
            self.by_file[path].append(tag)
        self.metadata = dict(
            backend=PROFILE,
            frontend_profile=PROFILE,
            graph_scope="file",
            graph_schema="complete-definition-nodes-v1",
            files=1,
            nodes=len(self.graph),
            edges=self.graph.number_of_edges(),
            source_sha256={path: hashlib.sha256(data).hexdigest()},
            file_info={path: info},
            reference_occurrences=sum(t["kind"] == "ref" for t in tags),
            resolution="file-local containment and language-resolved calls",
            build_seconds=time.monotonic() - started,
            file_structure_revision=FILE_STRUCTURE_REVISION,
            graph_lifecycle="snapshot-before-read",
            structure_revision="contextpruner-python-structure-v1",
        )
        if lang in ("c", "cpp"):
            from cc_structure import REVISION

            self.metadata.update(cc_structure_revision=REVISION, structure_revision=REVISION)

    def source_bytes(self, path):
        if path != self.path:
            raise ValueError("File graph cannot read another file")
        return self.data

    def export(self):
        return dict(
            metadata=self.metadata,
            nodes=list(self.graph.nodes.values()),
            edges=[
                dict(source=left, target=right, **edge)
                for left, right, edge in self.graph.edges(data=True)
            ],
        )


class FileGraphStore:
    """Bound the LRU of latest file snapshots; eviction never changes selection."""

    MAX_GRAPHS = 32
    MAX_SOURCE_BYTES = 64 * 1024 * 1024

    def __init__(self, index, tokenizer, header_language=None, *, profile=PROFILE):
        if profile != PROFILE:
            raise ValueError("Unknown file graph profile")
        self.index = Path(index)
        self.tokenizer, self.header_language = tokenizer, header_language
        # One latest immutable snapshot per actually read path; no repository scan.
        self.cached_graphs = OrderedDict()
        self.cached_source_bytes = 0
        self.seed_group = None
        self.seed_responses = {}

    def count(self, text):
        return len(self.tokenizer.encode(text, add_special_tokens=False).ids)

    def select(self, record, call_model):
        started = time.monotonic()
        group = record.get("selection_group")
        if not group or group != self.seed_group:
            self.seed_responses.clear()
            self.seed_group = group
        data = base64.b64decode(record["source_snapshot_base64"], validate=True)
        digest = hashlib.sha256(data).hexdigest()
        if digest != record["source_sha256"]:
            return dict(decision="keep_all", reason="snapshot_mismatch")
        graph, cache_hit = self._snapshot_graph(record["path"], data, digest)
        key = (record["path"], digest, self.header_language)
        artifact_id = hashlib.sha256(json.dumps(key).encode()).hexdigest()
        artifact = self.index / "files" / artifact_id / "graph.json"
        write_json(artifact, graph.export(), only_missing=True)
        audit = dict(
            path=record["path"],
            source_sha256=digest,
            scope="file",
            nodes=len(graph.graph),
            edges=graph.graph.number_of_edges(),
            cache_hit=cache_hit,
            graph_path=str(artifact),
            lookup_seconds=time.monotonic() - started,
            build_seconds=0 if cache_hit else graph.metadata["build_seconds"],
        )
        result = graph_select(record, graph, call_model, seed_response_cache=self.seed_responses)
        audit.update(
            file_structure_revision=FILE_STRUCTURE_REVISION,
            structure_revision=graph.metadata.get("structure_revision"),
        )
        if graph.metadata.get("cc_structure_revision"):
            audit["cc_structure_revision"] = graph.metadata["cc_structure_revision"]
        result["file_graph"] = audit
        return result

    def _snapshot_graph(self, path, data, digest):
        """Reuse the snapshot graph between local preflight and selection."""
        key = (path, digest, self.header_language)
        cached = self.cached_graphs.pop(path, None)
        if cached is not None:
            self.cached_source_bytes -= len(cached[1].data)
        cache_hit = cached is not None and key == cached[0]
        if cache_hit:
            graph = cached[1]
        else:
            graph = FileSnapshotGraph(path, data, self.tokenizer, self.header_language)
            if graph.metadata["file_info"][path]["language"] == "python":
                from python_calls import ensure_resolved_calls

                ensure_resolved_calls(graph)
        if len(data) <= self.MAX_SOURCE_BYTES:
            self.cached_graphs[path] = (key, graph)
            self.cached_source_bytes += len(data)
            while (
                len(self.cached_graphs) > self.MAX_GRAPHS
                or self.cached_source_bytes > self.MAX_SOURCE_BYTES
            ):
                _, (_, evicted) = self.cached_graphs.popitem(last=False)
                self.cached_source_bytes -= len(evicted.data)
        return graph, cache_hit

    def preflight(self, record):
        from preselection import check

        data = base64.b64decode(record["source_snapshot_base64"], validate=True)
        digest = hashlib.sha256(data).hexdigest()
        if digest != record["source_sha256"]:
            return dict(eligible=False, reason="snapshot_mismatch")
        graph, cache_hit = self._snapshot_graph(record["path"], data, digest)
        result = check(record, graph)
        result["graph_cache_hit"] = cache_hit
        return result
