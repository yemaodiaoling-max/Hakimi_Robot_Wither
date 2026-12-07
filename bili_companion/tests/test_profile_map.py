"""The read-only profile/account map: uses come from the routing selectors, keys never print."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bili_companion.cognition.accounts import key_fingerprint
from bili_companion.cognition.gateway import HYDROGEN, INTERLEAVED_SPEECH
from test_account_diagnostics import OTHER_SECRET, SECRET, SOL, Temp


class ProfileMapTests(Temp):
    def write(self, name, *, model, key, mode='frames_transcript', host='relay.example.invalid'):
        path = self.root / name
        path.write_text(json.dumps(dict(base_url=f'https://{host}/v1', api_key_file=str(key),
                                        observer_model=model, media_mode=mode, single_pass=True)))
        return str(path)

    def setUp(self):
        super().setUp()
        self.config = {
            'state_dir': str(self.root / 'state'),
            'video_selection_profile': self.write('video_selection_profile.json', model=SOL, key=self.key, mode='text_only'),
            'qq_video_sol_profile': self.write('qq_video_sol_profile.json', model=SOL, key=self.key),
            'video_hydrogen_profile': self.write('video_hydrogen.json', model=HYDROGEN, key=self.key, mode=INTERLEAVED_SPEECH),
            'claude_video_profile': self.write('claude-video-sol.json', model=SOL, key=self.other),
            'unused_profile': self.write('unused.json', model=SOL, key=self.other),
            'gateway_key_file': str(self.other),
            'video_native_vertex_model': 'gemini-native',
        }
        self.config_path = self.root / 'watcher.json'
        self.config_path.write_text(json.dumps(self.config))

    @staticmethod
    def load(path, **_):
        raw = json.loads(Path(path).read_text())
        return SimpleNamespace(observer_model=raw['observer_model'], base_url=raw['base_url'],
                               api_key_file=raw['api_key_file'], raw=raw)

    def run_map(self, *args):
        out = io.StringIO()
        loader = self.load
        with patch('bili_companion.cognition.routing.load_profile', loader), \
                patch('bili_companion.cognition.routing.load_video_selection_profile',
                      lambda config, **_: loader(config['video_selection_profile'])), \
                patch('bili_companion.cognition.profile.load_profile', loader), redirect_stdout(out):
            from bili_companion.runtime import profiles
            profiles.main(['--config', str(self.config_path), *args])
        return out.getvalue()

    def test_map_derives_uses_flags_hidden_ones_and_prints_only_fingerprints(self):
        report = json.loads(self.run_map('--json'))
        rows = {row['key']: row for row in report['profiles']}
        first, second = key_fingerprint(self.key), key_fingerprint(self.other)
        selection = rows['video_selection_profile']
        self.assertEqual(selection['account'], first)
        self.assertEqual(selection['host'], 'relay.example.invalid')
        self.assertIn('video-selection', selection['uses'])
        self.assertIn('qq-summary', selection['uses'])
        self.assertIn('name hides use qq-summary', selection['flags'])
        claude = rows['claude_video_profile']
        self.assertEqual(claude['account'], second)
        self.assertIn('qq-observe:qq-claude-sol', claude['uses'])
        self.assertIn('qq-summary-fallback', claude['uses'])
        self.assertIn('claude-line', claude['labels'])
        self.assertTrue(any(flag.startswith('name says claude') for flag in claude['flags']))
        self.assertIn('video-line', rows['qq_video_sol_profile']['labels'])
        self.assertEqual(rows['video_native_vertex_model']['account'], second)
        self.assertIn('no companion routing use found', rows['unused_profile']['flags'])
        self.assertEqual(set(report['accounts']), {first, second})
        self.assertTrue(report['errors'])  # Review Sol has no account anchor in this config.
        table = self.run_map()
        for output in (table, json.dumps(report)):
            self.assertNotIn(SECRET, output)
            self.assertNotIn(OTHER_SECRET, output)
        self.assertIn('video_selection_profile', table)
        self.assertIn(first, table)
        self.assertFalse((self.root / 'state').exists())


if __name__ == '__main__':
    unittest.main()
