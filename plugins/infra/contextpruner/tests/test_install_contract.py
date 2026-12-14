"""Installer boundaries; isolated filesystem and mocked dependency provisioning."""
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from io import BytesIO, StringIO
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('manage', Path(__file__).resolve().parents[1]/'scripts/manage.py')
manage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manage)


class Download(BytesIO):
    def __init__(self, data, url='https://fixture.invalid/tokenizer.json'):
        super().__init__(data)
        self.url = url

    def geturl(self):
        return self.url


class InstallTests(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='contextpruner-install-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.prefix, self.config = self.root/'runtime', self.root/'config'
        self.tokenizer = self.root/'tokenizer.json'
        self.tokenizer.write_text('{}')
        self.common = ['--prefix', str(self.prefix), '--config-dir', str(self.config)]
        self.options = ['--tokenizer', str(self.tokenizer), '--selector-base-url', 'https://example.invalid/v1', '--selector-model', 'fixture']
        self.link = self.config/'plugins/contextpruner'
        def provision(prefix, args):
            release = prefix/'releases/fixture'
            (release/'opencode').mkdir(parents=True, exist_ok=True)
            (release/'opencode/plugin.mjs').write_text('export function createPlugin() {}')
            (release/'claude').mkdir(exist_ok=True)
            (release/'claude/mod.mjs').write_text((Path(__file__).resolve().parents[1]/'claude/mod.mjs').read_text())
            return release, release/'.venv/bin/python'
        self.addCleanup(patch.stopall)
        patch.object(manage, 'provision', side_effect=provision).start()
        patch.object(manage, 'run', return_value=subprocess.CompletedProcess([], 0, 'opencode v2.2.7\n', '')).start()
        self.default_data = (manage.ROOT/'tests/fixtures/tokenizer.json').read_bytes()
        self.source = {**manage.tokenizer_source(), 'bytes': len(self.default_data),
                       'sha256': hashlib.sha256(self.default_data).hexdigest()}
        patch.object(manage, 'tokenizer_source', return_value=self.source).start()
        self.download = patch.object(manage, 'urlopen', side_effect=lambda *_args, **_kwargs: Download(self.default_data)).start()

    def call(self, action, *extra):
        manage.main([action, *self.common, *extra])

    def test_install_update_uninstall_preserve_other_plugins_and_user_data(self):
        neighbor = self.config/'plugins/other/data'
        neighbor.parent.mkdir(parents=True); neighbor.write_text('keep')
        self.call('install', *self.options)
        first = self.link.resolve()
        manifest = json.loads((first/'package.json').read_text())
        self.assertEqual(manifest['exports'], {'./server': './server.mjs', './tui': './tui.mjs'})
        self.assertIn('/opencode/tui.mjs', (first/'tui.mjs').read_text())
        config = json.loads((self.prefix/'config.json').read_text())
        self.assertNotIn('apiKey', config['selector'])
        self.assertEqual(config['activation'], 'session-command')
        self.assertNotIn('enabled', config)
        self.assertEqual(config['selector']['apiKeyEnv'], 'CONTEXTPRUNER_API_KEY')
        self.assertTrue(Path(config['tokenizer']).is_file())
        self.assertEqual(config['schemaVersion'], 1)
        config.pop('schemaVersion')
        config['version'] = 'previous-build'
        config['enabled'] = False
        (self.prefix/'config.json').write_text(json.dumps(config))
        self.call('install')
        updated = json.loads((self.prefix/'config.json').read_text())
        self.assertEqual(updated['activation'], 'session-command')
        self.assertIs(updated['enabled'], False)
        self.assertNotIn('version', updated)
        self.assertEqual(updated['schemaVersion'], 1)
        self.assertEqual(first, self.link.resolve())
        audit = self.prefix/'audit/evidence.json'; audit.parent.mkdir(); audit.write_text('keep')
        self.call('uninstall'); self.call('uninstall')
        self.assertFalse(os.path.lexists(self.link))
        self.assertEqual(audit.read_text(), 'keep')
        self.assertEqual(neighbor.read_text(), 'keep')
        self.assertTrue((self.prefix/'config.json').is_file())

    def test_pi_install_update_uninstall_preserve_native_config_and_other_extensions(self):
        options=['--harness', 'pi', *self.options]
        native=self.config/'settings.json';native.parent.mkdir();native.write_text('{"native": true}')
        neighbor=self.config/'extensions/other.js';neighbor.parent.mkdir();neighbor.write_text('keep')
        with patch.object(manage, 'run', return_value=subprocess.CompletedProcess([], 0, '0.84.2\n', '')):
            self.call('install', *options)
            link=self.config/'extensions/contextpruner'
            first=link.resolve();manifest=json.loads((first/'package.json').read_text())
            self.assertEqual(manifest['pi']['extensions'], ['./index.js'])
            self.assertIn('createPiExtension', (first/'index.js').read_text())
            self.assertNotIn('pi-coding-agent', (first/'index.js').read_text())
            self.assertEqual(json.loads((self.prefix/'config.json').read_text())['harness'], 'pi')
            self.call('install', '--harness', 'pi')
            self.assertEqual(first, link.resolve())
            self.call('uninstall', '--harness', 'pi');self.call('uninstall', '--harness', 'pi')
            self.assertFalse(link.is_symlink())
        self.assertEqual(native.read_text(), '{"native": true}')
        self.assertEqual(neighbor.read_text(), 'keep')
        self.assertFalse(self.link.exists())

    def test_claude_install_update_uninstall_preserve_native_settings(self):
        self.config.mkdir();settings=self.config/'settings.json';settings.write_text('{"model":"native"}')
        neighbor=self.config/'skills/other';neighbor.mkdir(parents=True);(neighbor/'SKILL.md').write_text('keep')
        with patch.object(manage, 'run', return_value=subprocess.CompletedProcess([], 0, '2.1.337 (Claude Code)\n', '')):
            self.call('install', '--harness', 'claude', *self.options)
            link=self.config/'skills/contextpruner';first=link.resolve()
            self.assertTrue((first/'hooks/register.mjs').is_file())
            self.assertNotIn('tool.register', (first/'hooks/register.mjs').read_text())
            self.assertEqual(json.loads((first/'hooks/hooks.json').read_text())['modules'], ['./register.mjs'])
            self.assertEqual(json.loads((self.prefix/'config.json').read_text())['harness'], 'claude')
            self.call('install', '--harness', 'claude')
            self.assertEqual(first, link.resolve())
            self.call('uninstall', '--harness', 'claude');self.call('uninstall', '--harness', 'claude')
            self.assertFalse(link.is_symlink())
        self.assertEqual(settings.read_text(), '{"model":"native"}')
        self.assertEqual((neighbor/'SKILL.md').read_text(), 'keep')

    def test_codex_merge_update_uninstall_preserves_other_hooks_and_config(self):
        self.config.mkdir();native=self.config/'config.toml';native.write_text('model="native"\n')
        other={'hooks':[{'type':'command','command':'echo existing'}]}
        hookfile=self.config/'hooks.json';hookfile.write_text(json.dumps({'description':'keep','hooks':{'PostToolUse':[other]}}))
        with patch.object(manage, 'run', return_value=subprocess.CompletedProcess([], 0, 'codex-cli 0.166.0\n', '')):
            self.call('install','--harness','codex',*self.options)
            first=json.loads(hookfile.read_text())
            self.assertEqual(len(first['hooks']['PostToolUse']),2)
            self.assertNotIn('trusted_hash',native.read_text())
            self.call('install','--harness','codex')
            self.assertEqual(first,json.loads(hookfile.read_text()))
            self.call('uninstall','--harness','codex');self.call('uninstall','--harness','codex')
        self.assertEqual(json.loads(hookfile.read_text()),{'description':'keep','hooks':{'PostToolUse':[other]}})
        self.assertEqual(native.read_text(),'model="native"\n')


    def test_failed_update_restores_previous_configuration_and_registration(self):
        self.call('install', *self.options)
        target = self.link.resolve(); old_config = (self.prefix/'config.json').read_bytes()
        with patch.object(manage.OpenCode, 'register', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(OSError, 'disk full'):
                self.call('install', '--selector-model', 'replacement')
        self.assertEqual(self.link.resolve(), target)
        self.assertEqual((self.prefix/'config.json').read_bytes(), old_config)


    def test_file_configuration_cli_precedence_relative_paths_and_secret_permissions(self):
        path = self.root/'settings.json'
        path.write_text(json.dumps({'tokenizer':'tokenizer.json', 'prefix':'file-prefix',
            'configDir':'file-config', 'selector':{'baseUrl':'https://example.invalid/v1',
            'modelId':'file-model','apiKey':'file-secret'}, 'gate':{'modelId':'judge','apiKey':'judge-secret'}}))
        output = StringIO()
        with redirect_stdout(output):
            self.call('install','--config',str(path),'--selector-model','cli-model','--api-key','cli-secret')
        settings = json.loads((self.prefix/'config.json').read_text())
        self.assertEqual(settings['selector']['modelId'],'cli-model')
        self.assertEqual(settings['selector']['apiKey'],'cli-secret')
        self.assertEqual(settings['gate']['apiKey'],'judge-secret')
        self.assertEqual((self.prefix/'config.json').stat().st_mode & 0o777,0o600)
        self.assertEqual(Path(settings['tokenizer']).read_text(),'{}')
        self.assertNotIn('secret',output.getvalue())
        self.assertFalse((self.root/'file-prefix').exists())

    def test_default_tokenizer_and_updates_preserve_explicit_selection(self):
        self.call('install', '--selector-base-url', 'http://localhost:1234/v1', '--selector-model', 'fixture')
        config = json.loads((self.prefix/'config.json').read_text())
        self.assertEqual(Path(config['tokenizer']).read_bytes(), self.default_data)
        self.assertEqual(config['tokenizerSource'], 'default')
        self.assertTrue(Path(config['tokenizer']).is_relative_to(self.prefix))
        self.call('install')
        self.assertEqual(self.download.call_count, 1)
        self.call('install', '--tokenizer', str(self.tokenizer))
        selected = json.loads((self.prefix/'config.json').read_text())['tokenizer']
        self.assertEqual(Path(selected).read_text(), '{}')
        self.tokenizer.unlink()
        self.call('install')
        self.assertEqual(json.loads((self.prefix/'config.json').read_text())['tokenizer'], selected)
        self.assertEqual(self.download.call_count, 1)

    def test_bad_download_never_installs_or_changes_existing_registration(self):
        self.call('install', *self.options)
        target=self.link.resolve();before=(self.prefix/'config.json').read_bytes()
        for data in (b'', b'{}', b'x'*len(self.default_data), self.default_data+b'x'):
            with self.subTest(bytes=len(data)):
                self.download.side_effect=lambda *_args, **_kwargs: Download(data)
                with self.assertRaisesRegex(ValueError, 'pinned'):
                    self.call('install', '--tokenizer', 'default')
                self.assertEqual((self.prefix/'config.json').read_bytes(), before)
                self.assertEqual(self.link.resolve(), target)
                self.assertEqual(list((self.prefix/'cache/tokenizers').iterdir()), [])

    def test_download_rejects_insecure_source_and_redirect(self):
        with self.assertRaisesRegex(ValueError, 'HTTPS'):
            manage.fetch_tokenizer(self.root/'cache', 'http://example.invalid/tokenizer.json')
        self.download.assert_not_called()
        self.download.side_effect=lambda *_args, **_kwargs: Download(self.default_data, 'http://example.invalid/file')
        with self.assertRaisesRegex(ValueError, 'insecure'):
            manage.fetch_tokenizer(self.root/'cache')
        self.assertEqual(list((self.root/'cache').iterdir()), [])


if __name__ == '__main__':
    unittest.main()
