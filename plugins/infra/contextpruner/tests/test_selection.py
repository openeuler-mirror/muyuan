import ast
import base64
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
from file_graph import FileSnapshotGraph, FileGraphStore
from selection import select
from selection_helpers import complement
from preselection import check

SOURCE = '''import os

def child(value):
    return grandchild(value)

def grandchild(value):
    return value + 1

def target(value):
    prepared = value + 1
    if value < 0:
        unused = value * 100
    if value > 0:
        answer = child(prepared)
    return value

def caller(value):
    return target(value)

def unrelated(value):
    return value * 99
'''

class SelectionTests(unittest.TestCase):
    def run_selection(self, source=SOURCE, start=1, end=None, seeds=('target',), choose=None, protected=()):
        data = source.encode()
        end = end or len(source.splitlines())
        graph = FileSnapshotGraph('sample.py', data)
        graph.count = len
        record = dict(path='sample.py', start=start, end=end,
                      body_text='\n'.join(source.splitlines()[start-1:end]),
                      source_sha256=hashlib.sha256(data).hexdigest(), question='Inspect target behavior',
                      task='Investigate the result',
                      protected_ranges=list(protected),
                      tool_context={'name': 'bash', 'arguments': {'command': 'cat sample.py'}})
        calls = []

        def model(system, prompt, phase):
            context = json.loads(prompt)
            calls.append((system, context, phase))
            if phase == 'seed':
                return {'query_entity_ids': [tag['id'] for tag in context['candidates'] if tag['qualified'] in seeds]}
            return choose(context['candidates']) if choose else {'keep_entity_ids': []}

        result = select(record, graph, model)
        text = '\n'.join(line for a, b in result.get('ranges', [[start, end]])
                         for line in source.splitlines()[a-1:b])
        return result, calls, text

    def test_reread_protection_preserves_nested_class_headers_and_decorators(self):
        source = ('@decorate\nclass Outer:\n    class Widget(\n        Base,\n    ):\n'
                  '        def first(self):\n            return 1\n'
                  '        @decorate\n        def second(self):\n            return 2\n'
                  '        def third(self):\n            return 3\n'
                  'def outside():\n    return 4\ndef unused():\n    return 5\n')
        first, _, _ = self.run_selection(source, start=6, end=12, seeds=('Outer.Widget.first',))
        protected = complement(first['ranges'], 6, 12)
        result, _, text = self.run_selection(source, seeds=('outside',), protected=protected)
        for expected in ['@decorate\nclass Outer:', '    class Widget(', '        Base,',
                         '        @decorate\n        def second', '        def third', 'def outside']:
            self.assertIn(expected, text)
        self.assertNotIn('def first', text)
        self.assertNotIn('def unused', text)
        ast.parse(text)
        graph = FileSnapshotGraph('sample.py', source.encode())
        graph.count = len
        proof = check(dict(path='sample.py', start=1, end=len(source.splitlines()), body_text=source,
                           source_sha256=hashlib.sha256(source.encode()).hexdigest(), protected_ranges=protected,
                           preselection={'minRemovableTokens': 0}), graph)
        self.assertTrue(proof['eligible'], proof)
        self.assertEqual(proof['effective_unit_count'], 3)  # first, outside, unused
        for start, end in proof['removable_ranges']:
            self.assertFalse(any(start <= b and a <= end for a, b in protected))
        # No protection carries over to a different snapshot's record.
        _, _, unprotected = self.run_selection(source.replace('return 2', 'return 20'), seeds=('outside',))
        self.assertNotIn('class Outer', unprotected)

    def test_partial_protection_keeps_the_whole_definition(self):
        source = 'class C:\n    def method(self):\n        return 1\ndef target():\n    return 2\n'
        _, _, text = self.run_selection(source, protected=[[3, 3]])
        self.assertIn('class C:', text)
        self.assertIn('def method', text)
        ast.parse(text)

    def test_protected_only_window_skips_selection_and_budget(self):
        source = 'class C:\n    def method(self):\n        return 1\n'
        result, requests, text = self.run_selection(source, seeds=('C',), protected=[[3, 3]])
        self.assertEqual(requests, [])
        self.assertEqual(result['decision'], 'keep_all')
        self.assertEqual(text, source.rstrip('\n'))
        graph = FileSnapshotGraph('sample.py', source.encode())
        graph.count = len
        proof = check(dict(path='sample.py', start=1, end=3, body_text=source,
                           source_sha256=hashlib.sha256(source.encode()).hexdigest(),
                           protected_ranges=[[3, 3]]), graph)
        self.assertFalse(proof['eligible'])
        self.assertEqual(proof['removable_tokens'], 0)

    def test_direct_callee_survives_trailing_comments_and_comprehensions(self):
        for expression in ['helper(xs)', '[helper(x) for x in xs]', '{helper(x) for x in xs}',
                           '{x: helper(x) for x in xs}', '(helper(x) for x in xs)']:
            with self.subTest(expression=expression):
                source = ('def helper(x):\n    return x\n    # trailing helper comment\n'
                          'def target(xs):\n    return ' + expression + '\n    # trailing target comment\n'
                          'def unrelated():\n    return 0\n')
                _, _, text = self.run_selection(source)
                self.assertIn('def helper', text)
                self.assertNotIn('def unrelated', text)

    def test_outgoing_one_hop_excludes_incoming_and_second_hop(self):
        result, _, text = self.run_selection()
        self.assertIn('def target', text)
        self.assertIn('def child', text)
        self.assertNotIn('def grandchild', text)
        self.assertNotIn('def caller', text)
        self.assertNotIn('def unrelated', text)
        self.assertTrue(all(edge['relation'] == 'invoke' for edge in result['evidence']['edges']))
        self.assertEqual(result['evidence']['relation_policy'], 'outgoing-invoke-only')

    def test_class_seed_retains_visible_class_and_does_not_follow_inheritance(self):
        source = '''class Base:
    def inherited(self):
        return 1
class Child(Base):
    def own(self):
        return 2
def unrelated():
    return 3
'''
        _, calls, text = self.run_selection(source=source, seeds=('Child',))
        self.assertIn('class Child(Base)', text)
        self.assertIn('def own', text)
        self.assertNotIn('class Base:', text)
        self.assertNotIn('def unrelated', text)
        self.assertEqual(len(calls), 1)
        ast.parse(text)

    def test_method_seed_keeps_owner_header_and_omits_sibling(self):
        source = 'class Owner:\n    def target(self):\n        return 1\n    def other(self):\n        return 2\n'
        _, _, text = self.run_selection(source=source, seeds=('Owner.target',))
        self.assertIn('class Owner:', text)
        self.assertIn('def target', text)
        self.assertNotIn('def other', text)
        ast.parse(text)

    def test_fragment_without_removable_definition_skips_seed_model(self):
        result, calls, text = self.run_selection(start=13, end=14)
        self.assertEqual(result['reason'], 'no_removable_units')
        self.assertEqual(calls, [])
        self.assertEqual(text, '\n'.join(SOURCE.splitlines()[12:14]))

    def test_seed_input_keeps_window_and_ids_but_only_adds_signatures(self):
        _, calls, _ = self.run_selection(start=13, end=21)
        context = calls[0][1]
        self.assertEqual(context['windows'][0]['body_text'], '\n'.join(SOURCE.splitlines()[12:21]))
        candidate = next(row for row in context['candidates'] if row['qualified'] == 'target')
        self.assertEqual(candidate['signature'], 'def target(value):')
        self.assertNotIn('prepared = value + 1', json.dumps(context))

    def test_store_reuses_seed_response_only_within_the_same_shell_call(self):
        data = SOURCE.encode()
        windows = [dict(start=9, end=15, body_text='\n'.join(SOURCE.splitlines()[8:15])),
                   dict(start=17, end=18, body_text='\n'.join(SOURCE.splitlines()[16:18]))]
        base = dict(path='sample.py', source_sha256=hashlib.sha256(data).hexdigest(),
                    source_snapshot_base64=base64.b64encode(data).decode(), question='Inspect target',
                    task='Inspect target', group_windows=windows,
                    selection_group='bash-1', tool_context={'name': 'bash', 'arguments': {'command': 'sed views'}})
        calls = []
        def model(system, prompt, phase):
            calls.append(phase)
            return {'query_entity_ids': [row['id'] for row in json.loads(prompt)['candidates'] if row['qualified'] == 'target']}
        tokenizer = SimpleNamespace(encode=lambda text, **kw: SimpleNamespace(ids=list(text)))
        with tempfile.TemporaryDirectory() as directory:
            store = FileGraphStore(directory, tokenizer)
            first = store.select(dict(base, **windows[0], raw_output=windows[0]['body_text']), model)
            second = store.select(dict(base, **windows[1], raw_output=windows[1]['body_text']), model)
            third = store.select(dict(base, **windows[0], raw_output=windows[0]['body_text'], selection_group='bash-2'), model)
        self.assertEqual(calls, ['seed', 'seed'])
        self.assertFalse(first['graph_selection']['seed_cache_hit'])
        self.assertTrue(second['graph_selection']['seed_cache_hit'])
        self.assertFalse(third['graph_selection']['seed_cache_hit'])

if __name__ == '__main__':
    unittest.main()
