"""Regression coverage for binding ambiguity, installer state and the worker protocol."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'runtime'))
from file_graph import FileSnapshotGraph
from python_calls import python_dependencies
spec = importlib.util.spec_from_file_location('review_manage', ROOT / 'scripts/manage.py')
manage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manage)


class BindingReviewTests(unittest.TestCase):
    def calls(self, source):
        graph = FileSnapshotGraph('sample.py', source.encode())
        self.assertEqual(graph.metadata['file_info']['sample.py']['errors'], [])
        return python_dependencies(graph, graph.data)[1]

    def test_pattern_captures_shadow_outer_functions(self):
        for pattern in ['{"fn": helper}', '[*helper]', '{**helper}', 'helper']:
            with self.subTest(pattern=pattern):
                calls = self.calls('def helper():\n    return 1\ndef target(data):\n    match data:\n        case '+pattern+':\n            return helper()\n')
                self.assertEqual(calls, [])

    def test_match_definitions_are_conditional(self):
        self.assertEqual(self.calls('def target(data):\n    match data:\n        case 0:\n            def helper():\n                return 1\n    return helper()\n'), [])

    @unittest.skipUnless(sys.version_info >= (3, 11), 'except* requires Python 3.11')
    def test_try_star_definitions_are_conditional(self):
        self.assertEqual(self.calls('def target():\n    try:\n        def helper():\n            return 1\n    except* Exception:\n        pass\n    return helper()\n'), [])

    def test_match_class_and_capture_cannot_establish_certain_bases(self):
        for source in [
            'match value:\n    case 0:\n        class Base:\n            pass\nclass Derived(Base):\n    pass\n',
            'class Base:\n    pass\nmatch value:\n    case {"base": Base}:\n        class Derived(Base):\n            pass\n',
        ]:
            graph = FileSnapshotGraph('sample.py', source.encode())
            tag = next(t for t in graph.graph.nodes.values() if t['name'] == 'Derived')
            base = tag['python_structure']['bases'][0]
            self.assertTrue(base.get('uncertain') or base.get('target') is None, base)


class InstallerReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='contextpruner-review-install-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.tokenizer = self.root / 'tokenizer.json'
        self.tokenizer.write_text('{}', encoding='utf-8')
        self.args = SimpleNamespace(harness='opencode', tokenizer=str(self.tokenizer), tokenizer_url=None,
            node=None, reset_gate=False, selector_base_url=None, selector_model=None, api_key=None,
            api_key_env=None, gate_base_url=None, gate_model=None, gate_api_key=None, gate_api_key_env=None)
        self.previous = {'harness':'opencode','selector':{'baseUrl':'http://localhost:1/v1','modelId':'fixture',
            'apiKey':'OLD_TEST_KEY'},'gate':{'apiKey':'OLD_GATE_KEY','modelId':'old-gate'}}

    def test_file_and_cli_auth_switches_remove_old_fields(self):
        new = manage.configuration(self.args, self.previous, {'selector':{'apiKeyEnv':'SELECTOR_KEY'},'gate':{'apiKeyEnv':'GATE_KEY'}})
        self.assertNotIn('apiKey', new['selector']); self.assertNotIn('apiKey', new['gate'])
        self.args.api_key = 'NEW_TEST_KEY'; self.args.gate_api_key = 'NEW_GATE_KEY'
        switched = manage.configuration(self.args, new, {})
        self.assertNotIn('apiKeyEnv', switched['selector']); self.assertNotIn('apiKeyEnv', switched['gate'])
        self.args.api_key = None; self.args.gate_api_key = None; self.args.api_key_env = 'CLI_KEY'
        override = manage.configuration(self.args, self.previous, {'selector':{'apiKey':'FILE_KEY'}})
        self.assertNotIn('apiKey', override['selector']); self.assertEqual(override['selector']['apiKeyEnv'], 'CLI_KEY')

    def test_explicit_gate_reset_and_unspecified_preservation(self):
        self.assertEqual(manage.configuration(self.args, self.previous, {})['gate'], self.previous['gate'])
        self.assertEqual(manage.configuration(self.args, self.previous, {'gate':None})['gate'], {})
        self.args.reset_gate = True
        self.assertEqual(manage.configuration(self.args, self.previous, {'gate':{'modelId':'new'}})['gate'], {'modelId':'new'})

    def test_node_shim_path_is_preserved(self):
        shim = self.root / 'node'; shim.symlink_to('/bin/true'); self.args.node = str(shim)
        config = manage.configuration(self.args, self.previous, {})
        self.assertEqual(config['node'], str(shim))
        manage.write_json(self.root / 'config.json', config)
        files = manage.Claude.registration_files(self.root, ROOT)
        self.assertIn(str(shim), files['hooks/installation.mjs'])

    def test_incomplete_provision_retries_and_marks_ready_only_after_validation(self):
        prefix = self.root / 'install'; attempts = []
        def run(args, **kwargs):
            args = [str(x) for x in args]; attempts.append(args)
            if '--version' in args:
                return subprocess.CompletedProcess(args,0,'v24.0.0-rc.1\n','')
            if args[:2] == ['uv','venv']:
                directory = Path(args[-1])
                if directory.exists() and '--clear' not in args: raise RuntimeError('existing venv')
                directory.mkdir(parents=True, exist_ok=True)
            if args[:3] == ['uv','pip','install'] and sum(x[:3]==['uv','pip','install'] for x in attempts)==1:
                raise subprocess.CalledProcessError(1,args)
            return subprocess.CompletedProcess(args,0,'','')
        args = SimpleNamespace(node='node',python=sys.executable)
        with patch.object(manage,'run',side_effect=run),patch.object(manage.shutil,'which',return_value='uv'):
            with self.assertRaises(subprocess.CalledProcessError): manage.provision(prefix,args)
            self.assertFalse(list(prefix.rglob('.ready.json')))
            release,_ = manage.provision(prefix,args)
            self.assertTrue((release/'.ready.json').is_file())
            count=len(attempts);manage.provision(prefix,args)
            self.assertEqual(len(attempts),count+1)  # only the Node capability check


class WorkerProtocolTests(unittest.TestCase):
    def test_preflight_errors_keep_the_protocol_and_utf8_locale_independent(self):
        with tempfile.TemporaryDirectory(prefix='contextpruner-worker-review-') as root:
            requests = [dict(id=1,op='preflight',record={}),dict(id=2,op='count_tokens',texts=['中文'])]
            run = subprocess.run([sys.executable,str(ROOT/'runtime/entity_worker.py'),
                '--root',root,'--index',str(Path(root)/'index'),'--tokenizer',str(ROOT/'tests/fixtures/tokenizer.json')],
                input=''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in requests).encode('utf-8'),capture_output=True,timeout=10,
                env={**os.environ,'LC_ALL':'C','PYTHONUTF8':'0','PYTHONCOERCECLOCALE':'0'})
            self.assertEqual(run.returncode,0,run.stderr.decode('utf-8'))
            rows=[json.loads(line) for line in run.stdout.decode('utf-8').splitlines()]
            self.assertEqual(rows[1]['id'],1);self.assertIs(rows[1]['result']['eligible'],False)
            self.assertEqual(rows[1]['result']['reason'],'worker_error');self.assertIn('error',rows[1]['result'])
            self.assertEqual(rows[2]['id'],2);self.assertGreater(rows[2]['result']['counts'][0],0)

if __name__ == '__main__': unittest.main()
