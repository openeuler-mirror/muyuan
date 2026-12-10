"""Minimum removable-unit budget is checked before Gate or Selector requests."""
import hashlib
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
from file_graph import FileSnapshotGraph
from preselection import DEFAULTS, check, configuration

ONE = '''static int partial_tail_owner(int a)
{
	int total = 0;
	for (int i = 0; i < a; i++)
		total += i * 3;
	return total;
}

static int only_unit(int b)
{
	int total = 0;
	for (int i = 0; i < b; i++)
		total += i * 5;
	if (total > 100)
		total -= 7;
	return total;
}
'''
TWO = ONE + '''
static int second_unit(int c)
{
	int total = 0;
	for (int i = 0; i < c; i++)
		total += i * 9;
	return total;
}
'''


def record(source, start, units):
    lines = source.splitlines(keepends=True)
    body = ''.join(lines[start - 1:])
    return dict(path='m.c', start=start, end=len(lines), body_text=body, source_sha256=hashlib.sha256(source.encode()).hexdigest(), protected_ranges=[],
                preselection=dict(DEFAULTS, minRemovableTokens=1, minRemovableUnits=units))


def graph(source):
    g = FileSnapshotGraph('m.c', source.encode())
    g.count = len
    return g


class MinUnitsTests(unittest.TestCase):
    def test_default_and_validation(self):
        self.assertEqual(DEFAULTS['minRemovableUnits'], 2)
        for bad in (0, 1.5, '2'):
            with self.assertRaises(ValueError):
                configuration({'minRemovableUnits': bad})

    def test_single_removable_unit(self):
        # Window starts inside the first function: one complete removable definition remains.
        g = graph(ONE)
        self.assertTrue(check(record(ONE, 3, 1), g)['eligible'])
        result = check(record(ONE, 3, 2), g)
        self.assertEqual((result['eligible'], result['reason']), (False, 'below_min_removable_units'))
        self.assertEqual(result['effective_unit_count'], 1)

    def test_two_removable_units_pass(self):
        g = graph(TWO)
        result = check(record(TWO, 3, 2), g)
        self.assertTrue(result['eligible'], result)
        self.assertEqual(result['effective_unit_count'], 2)


if __name__ == '__main__':
    unittest.main()
