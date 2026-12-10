"""Executable graph/selection assertions, with original source and deterministic model decisions."""
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'runtime'))
from tokenizers import Tokenizer
from file_graph import FileSnapshotGraph
from name_hints import collect_name_hints

CASES = json.loads((ROOT/'tests/fixtures/cc-contracts.json').read_text())
NOISE = ''.join('int irrelevant_%d() {\n return %d;\n}\n' % (i, i) for i in range(25))


class CCStructureTests(unittest.TestCase):
    def assert_partial_question(self, filename, source, question, expected):
        source += NOISE
        graph=FileSnapshotGraph(filename,source.encode(),
            Tokenizer.from_file(str(ROOT/'tests/fixtures/tokenizer.json')))
        definitions=graph.by_file[filename]
        record=dict(path=filename,question=question,entity='')
        hints=collect_name_hints(record,definitions,definitions)
        selected={graph.graph.nodes[m['id']]['qualified'] for m in hints['matches']}
        self.assertEqual(selected,set(expected))

    def test_c_function_prefix_is_resolved_on_real_graph(self):
        self.assert_partial_question('p.c',
            'int parse_header(void) {\n return 1;\n}\nint parse_payload(void) {\n return 2;\n}\n',
            'Inspect parse_', ['parse_header','parse_payload'])

    def test_cpp_method_prefix_keeps_namespace_and_owner_on_real_graph(self):
        self.assert_partial_question('p.cpp',
            'namespace net {\nclass Packet {\npublic:\n int serialize_header() {\n  return 1;\n }\n'
            ' int serialize_payload() {\n  return 2;\n }\n};\n}\n',
            'Inspect net::Packet::serialize', ['net::Packet::serialize_header','net::Packet::serialize_payload'])

    def test_examples(self):
        for case in CASES:
            with self.subTest(case=case['id']):
                graph=FileSnapshotGraph(case['file'],(case['source']+NOISE).encode())
                names={n:t['qualified'] for n,t in graph.graph.nodes(data=True)}
                edges={(names[a],names[b],d['relation']) for a,b,d in graph.graph.edges(data=True)}
                self.assertTrue(set(map(tuple,case['edges']))<=edges)
                self.assertTrue(set(map(tuple,case.get('absent_edges',[]))).isdisjoint(edges))


if __name__=='__main__': unittest.main()
