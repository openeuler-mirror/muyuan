from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
from file_graph import FileSnapshotGraph
from python_calls import ensure_resolved_calls


def snapshot(source):
    graph = FileSnapshotGraph('a.py', source.encode())
    graph.count = len
    return graph


def calls(source):
    graph = snapshot(source)
    ensure_resolved_calls(graph)
    return {(graph.graph.nodes[a]['qualified'], graph.graph.nodes[b]['qualified'])
            for a, b, edge in graph.graph.edges(data=True) if edge['relation'] == 'invoke'}


class CallTests(unittest.TestCase):
    def test_definition_matching_ignores_trailing_comments_and_decorators(self):
        for prefix in ['', '@decorate\n', 'async ', '@decorate\nasync ']:
            with self.subTest(prefix=prefix):
                source = ('def helper(xs):\n    return xs\n    # trailing helper comment\n'
                          + prefix + 'def target(xs):\n    return helper(xs)\n    # trailing target comment\n')
                self.assertIn(('target', 'helper'), calls(source))

    def test_name_positions_handle_unicode_nested_names_and_continued_headers(self):
        source = ('# 中文\ndef 辅助(xs):\n    return xs\n'
                  'def outer():\n    def helper(xs):\n        return 辅助(xs)\n        # 尾注释\n'
                  '    def target(xs):\n        return helper(xs)\n    return target\n'
                  'def helper(xs):\n    return xs\n'
                  'def \\\ntarget(xs):\n    return helper(xs)\n')
        self.assertEqual(calls(source), {('outer.helper', '辅助'),
                         ('outer.target', 'outer.helper'), ('target', 'helper')})

    def test_comprehension_direct_calls(self):
        for expression in ['[helper(x) for x in xs]', '{helper(x) for x in xs}',
                           '{x: helper(x) for x in xs}', '(helper(x) for x in xs)',
                           '[[helper(y) for y in x] for x in xs]']:
            with self.subTest(expression=expression):
                self.assertEqual(calls('def helper(x):\n    return x\ndef target(xs):\n    return '
                                       + expression + '\n'), {('target', 'helper')})

    def test_comprehension_iterables_filters_and_body_use_the_correct_scope(self):
        helpers = ''.join('def ' + name + '(x):\n    return x\n'
                          for name in ['helper', 'source', 'accept', 'expand'])
        source = helpers + ('def target(xs):\n'
                            '    return [helper(y) for x in source(xs) if accept(x) for y in expand(x)]\n')
        self.assertEqual(calls(source), {('target', name) for name in ['helper', 'source', 'accept', 'expand']})
        self.assertEqual(calls(helpers + 'def target(xs):\n    return [helper for helper in helper(xs)]\n'),
                         {('target', 'helper')})
        self.assertEqual(calls(helpers + 'def target(xs):\n    return [helper(x) for helper, x in xs]\n'), set())
        self.assertEqual(calls(helpers + 'def target(xs):\n    values = [helper for helper in xs]\n    return helper(xs)\n'),
                         {('target', 'helper')})

    def test_comprehension_walrus_binds_outside_but_loop_targets_do_not(self):
        source = ('def helper(x):\n    return x\ndef target(xs, other):\n'
                  '    values = [[(helper := other) for y in x] for x in xs]\n'
                  '    return helper(xs)\n')
        self.assertEqual(calls(source), set())

    def test_comprehension_headers_async_and_receiver_shadowing(self):
        self.assertEqual(calls('def helper(x):\n    return x\ndef target(xs=[helper(x) for x in items]):\n    return xs\n'),
                         {('target', 'helper')})
        self.assertEqual(calls('def helper(x):\n    return x\nasync def target(xs):\n    return [helper(x) async for x in xs]\n'),
                         {('target', 'helper')})
        source = 'class C:\n    def helper(self, x):\n        return x\n    def target(self, xs):\n        return '
        self.assertEqual(calls(source + '[self.helper(x) for x in xs]\n'), {('C.target', 'C.helper')})
        self.assertEqual(calls(source + '[self.helper(x) for self, x in xs]\n'), set())

    def test_resolution_is_idempotent_and_does_not_use_name_only_edges(self):
        graph = snapshot('def work():\n    pass\ndef run(work):\n    work()\n')
        self.assertFalse(any(e['relation']=='invoke' for _,_,e in graph.graph.edges(data=True)))
        ensure_resolved_calls(graph)
        first=list(graph.graph.edges(keys=True,data=True))
        ensure_resolved_calls(graph)
        self.assertEqual(list(graph.graph.edges(keys=True,data=True)),first)
        self.assertFalse(any(e['relation']=='invoke' for _,_,_,e in first))

    def test_external_super_never_matches_unrelated_constructor(self):
        source = ('class UserChangeForm(forms.ModelForm):\n'
                  '    def __init__(self):\n        super().__init__()\n'
                  'class AuthenticationForm(forms.Form):\n'
                  '    def __init__(self):\n        pass\n')
        graph = snapshot(source)
        ensure_resolved_calls(graph)
        self.assertFalse(calls(source))
        self.assertTrue(any(item.get('expression') == 'super().__init__'
                            for item in graph.metadata['call_resolution_limitations']))

    def test_self_super_and_lexical_targets(self):
        source = ('def helper():\n    return 1\n'
                  'class Base:\n    def work(self):\n        return helper()\n'
                  'class Child(Base):\n    def work(self):\n        return super().work()\n'
                  '    def run(self):\n        return self.work()\n'
                  'class Other:\n    def work(self):\n        return 2\n')
        self.assertEqual(calls(source), {('Base.work', 'helper'),
                         ('Child.work', 'Base.work'), ('Child.run', 'Child.work')})

    def test_multiple_inheritance_c3(self):
        source = ('class A:\n    def work(self):\n        pass\n'
                  'class B(A):\n    pass\n'
                  'class C(A):\n    def work(self):\n        pass\n'
                  'class D(B,C):\n    def run(self):\n        return self.work()\n')
        self.assertEqual(calls(source), {('D.run', 'C.work')})

    def test_shadowing_unknown_receivers_and_staticmethods(self):
        source = ('def work():\n    pass\n'
                  'def run(work, obj):\n    work()\n    obj.work()\n'
                  'class C:\n    def work(self):\n        pass\n'
                  '    @staticmethod\n    def run(self):\n        self.work()\n'
                  '    def other(self):\n        self = unknown\n        self.work()\n')
        self.assertEqual(calls(source), set())

    def test_shadowed_super_in_closure(self):
        source = ('class Base:\n    def work(self):\n        pass\n'
                  'def factory(super):\n    class Child(Base):\n'
                  '        def work(self):\n            super().work()\n')
        self.assertEqual(calls(source), set())

    def test_constructor_and_qualified_method(self):
        source = ('class A:\n    def __init__(self):\n        pass\n'
                  '    def work(self):\n        pass\n'
                  'def run():\n    A()\n    A.work(None)\n')
        self.assertEqual(calls(source), {('run', 'A'), ('run', 'A.__init__'), ('run', 'A.work')})


if __name__ == "__main__": unittest.main()
