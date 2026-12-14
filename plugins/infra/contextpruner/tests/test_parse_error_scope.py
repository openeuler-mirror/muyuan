"""Parse errors preserve affected definitions or the complete source window."""
import hashlib
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
from file_graph import FileSnapshotGraph
from selection import select
from parse_errors import assess
from preselection import DEFAULTS, check, configuration

# Kernel-style source: a top-level DEFINE_SEMAPHORE (ERROR + MISSING identifier) directly
# followed by a function, one function with rb_entry(..., struct T, ...), two clean functions.
SOURCE = '''#include "ar-internal.h"

static DEFINE_SEMAPHORE(call_limiter, 1000);
static int adjacent_after_error(int x)
{
	return x + 1;
}

static int lookup(struct rb_node *p)
{
	struct rxrpc_call *call = rb_entry(p, struct rxrpc_call, sock_node);
	return call->debug_id;
}

static int clean_one(int a)
{
	int total = 0;
	for (int i = 0; i < a; i++)
		total += i * 3;
	return total;
}

static int clean_two(int b)
{
	int total = 0;
	for (int i = 0; i < b; i++)
		total += i * 5;
	return total;
}
'''
PATH = 'net/rxrpc/sample.c'


def graph(source=SOURCE, path=PATH):
    result = FileSnapshotGraph(path, source.encode())
    result.count = len
    return result


def record(scope='window', source=SOURCE, path=PATH, question='Inspect clean_one'):
    policy = dict(DEFAULTS, minRemovableTokens=10)
    if scope:
        policy['parseErrorScope'] = scope
    value = dict(path=path, start=1, end=len(source.splitlines()), body_text=source,
                 source_sha256=hashlib.sha256(source.encode()).hexdigest(), question=question, task='Audit the sample', protected_ranges=[], preselection=policy,
                 tool_context={'name': 'read', 'arguments': {'path': path}})
    if scope:
        value['parse_error_scope'] = scope
    return value


def choose(name):
    calls = []

    def model(system, prompt, phase):
        calls.append(phase)
        data = json.loads(prompt)
        return {'query_entity_ids': [c['id'] for c in data['candidates'] if c['qualified'] == name]}
    return model, calls


def names(g, ids):
    return {g.graph.nodes[i]['name'] for i in ids}


class ParseErrorScopeTests(unittest.TestCase):

    def test_default_is_entity_and_invalid_scope_is_rejected(self):
        self.assertEqual(DEFAULTS['parseErrorScope'], 'entity')
        self.assertEqual(configuration(None)['parseErrorScope'], 'entity')
        with self.assertRaises(ValueError):
            configuration({'parseErrorScope': 'file'})
        with self.assertRaises(ValueError):
            assess({'errors': []}, [], 1, 1, 'file')


    def test_entity_scope_never_omits_protected_definitions(self):
        g = graph()
        model, calls = choose('clean_one')
        selected = select(record('entity'), g, model)
        self.assertEqual(selected['decision'], 'keep_entities')
        self.assertEqual(calls, ['seed'])
        dropped = names(g, selected['graph_selection']['dropped_entity_ids'])
        self.assertEqual(dropped, {'clean_two'})
        visible = set()
        for a, b in selected['ranges']:
            visible.update(range(a, b + 1))
        for line in [3, 4, 7, 9, 11, 13, 15, 21]:  # error lines, protected definitions, the seed
            self.assertIn(line, visible)
        self.assertFalse(visible & set(range(23, 30)))

    def test_entity_scope_with_only_protected_units_stays_unpruned(self):
        source = SOURCE.split('static int clean_one')[0]
        result = check(record('entity', source=source, question='Inspect lookup'), graph(source))
        self.assertEqual((result['eligible'], result['reason']), (False, 'no_removable_units'))

    def test_error_outside_read_still_protects_adjacent_definition(self):
        source = SOURCE[:SOURCE.index('static int lookup')] + SOURCE[SOURCE.index('static int clean_one'):]
        g = graph(source)
        item = record('entity', source=source)
        item.update(start=4, body_text=''.join(source.splitlines(keepends=True)[3:]))
        proof = check(item, g)
        self.assertEqual(names(g, proof['parse_error_scope']['protected_definition_ids']),
                         {'adjacent_after_error'})
        model, calls = choose('clean_one')
        result = select(item, g, model)
        self.assertNotIn('adjacent_after_error', names(g, result['graph_selection']['dropped_entity_ids']))
        self.assertIn('clean_two', names(g, result['graph_selection']['dropped_entity_ids']))

    def test_containment_and_language_and_type_limits(self):
        outer = dict(id='outer', start=1, end=20, start_byte=0, end_byte=400)
        inner = dict(id='inner', start=5, end=8, start_byte=80, end_byte=160)
        sibling = dict(id='sibling', start=10, end=14, start_byte=180, end_byte=300)
        info = dict(language='cpp', errors=[dict(type='ERROR', span=[6, 6])])
        result = assess(info, [outer, inner, sibling], 1, 20, 'entity')
        self.assertFalse(result['blocked'])
        self.assertEqual(result['protected_definition_ids'], ['inner', 'outer'])
        self.assertTrue(assess(dict(info, language='python'), [outer], 1, 20, 'entity')['blocked'])
        self.assertTrue(assess(dict(language='c', errors=[dict(type='compound_statement', span=[6, 6])]),
                               [outer], 1, 20, 'entity')['blocked'])
        self.assertFalse(assess(dict(language='c', errors=[dict(type='ERROR', span=[30, 30])]),
                                [outer], 1, 20, 'entity')['protected_definition_ids'])
        nonblocking = dict(language='c', errors=[dict(type='syntax_view_repair', span=[6, 6], blocks_selection=False)])
        self.assertEqual(assess(nonblocking, [outer], 1, 20, 'entity')['window_error_count'], 0)


if __name__ == '__main__':
    unittest.main()
