"""Account fingerprints on call records and structured QQ request diagnostics."""
from contextlib import redirect_stdout
from contextvars import ContextVar
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bili_companion.cognition.accounts import key_fingerprint, profile_account, tag_engine
from bili_companion.cognition.live import CognitionEngine
from bili_companion.memory import MemoryStore
from bili_companion.runtime import qq_request
from bili_companion.runtime.qq_request import (QQCallStore, QQVideoRequests, finalize_diagnostics,
                                               note_diagnostics)
from bili_companion.runtime.storage import Database

SECRET = 'sk-synthetic-NOT-A-REAL-KEY-0123456789abcdef'
OTHER_SECRET = 'sk-synthetic-second-account-fedcba9876543210'
SOL = 'gpt-6.2-sol'


class Temp(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.key = self.root / 'first.key'
        self.key.write_text(SECRET + '\n')
        self.other = self.root / 'second.key'
        self.other.write_text(OTHER_SECRET)


class FingerprintTests(Temp):
    def test_fingerprint_is_a_short_hash_and_never_contains_the_key(self):
        fingerprint = key_fingerprint(self.key)
        self.assertEqual(fingerprint, 'acct-' + hashlib.sha256(SECRET.encode()).hexdigest()[:6])
        self.assertNotIn(SECRET, fingerprint)
        self.assertFalse(any(SECRET[i:i + 5] in fingerprint for i in range(len(SECRET) - 4)))
        self.assertNotEqual(fingerprint, key_fingerprint(self.other))
        profile = SimpleNamespace(base_url='https://relay.example.invalid/v1', api_key_file=str(self.key))
        self.assertEqual(profile_account(profile), (fingerprint, 'relay.example.invalid'))
        self.assertEqual(profile_account(dict(base_url=profile.base_url, api_key_file=str(self.key)))[0], fingerprint)

    def test_missing_or_empty_key_has_no_fingerprint(self):
        empty = self.root / 'empty.key'
        empty.write_text('  \n')
        self.assertIsNone(key_fingerprint(empty))
        self.assertIsNone(key_fingerprint(self.root / 'absent.key'))
        self.assertIsNone(key_fingerprint(None))


class Client:
    def __init__(self, failure=None):
        self.failure = failure

    def generate(self, model, payload):
        if self.failure is not None:
            raise self.failure
        return {'_provider_response_metadata': {'reported_model': SOL}}


def refused():
    error = OSError('relay refused')
    error.code = 'provider_http_403'
    error.http_status = 403
    error.provider_code = 'NO_ELIGIBLE_API_KEY_GROUP'
    return error


class CallRecordTests(Temp):
    def setUp(self):
        super().setUp()
        self.database = Database(self.root / 'qq_requests.sqlite3')
        self.memory = MemoryStore(Database(self.root / 'native.sqlite3'))

    def engine(self, calls, client, key, profile):
        engine = CognitionEngine(client, calls, self.memory, single_pass=True, observer_model=SOL,
                                 decider_model=SOL, audit_costs=False, request_usd_limit='not-a-price')
        return tag_engine(engine, account=key_fingerprint(key), profile=profile)

    def test_existing_call_table_gains_account_columns_and_keeps_its_rows(self):
        with sqlite3.connect(self.database.path) as db:
            db.execute('''CREATE TABLE qq_model_calls (
                id TEXT PRIMARY KEY,owner TEXT NOT NULL,model TEXT,role TEXT,purpose TEXT,
                state TEXT NOT NULL,started REAL NOT NULL,finished REAL,error_code TEXT,
                http_status INTEGER,provider_code TEXT)''')
            db.execute("INSERT INTO qq_model_calls VALUES ('old','owner','m','r','p','completed',1,2,NULL,NULL,NULL)")
        calls = QQCallStore(self.database)
        QQCallStore(self.database)  # Idempotent on an already migrated database.
        old = calls.events_for(['old'])[0]
        self.assertEqual((old['state'], old['account'], old['profile']), ('completed', None, None))
        engine = self.engine(calls, Client(refused()), self.key, 'video_selection_profile')
        token = calls.owner.set('r' * 64)
        try:
            with self.assertRaises(Exception) as raised:
                engine._call(SOL, engine._payload('x', {}), purpose='video-qq-summary')
        finally:
            calls.owner.reset(token)
        failure = raised.exception
        self.assertEqual((failure.account, failure.profile), (key_fingerprint(self.key), 'video_selection_profile'))
        row = calls.events_for(failure.request_ids)[0]
        self.assertEqual((row['account'], row['profile'], row['http_status'], row['provider_code']),
                         (key_fingerprint(self.key), 'video_selection_profile', 403, 'NO_ELIGIBLE_API_KEY_GROUP'))
        for stored in self.root.glob('qq_requests.sqlite3*'):
            self.assertNotIn(SECRET.encode(), stored.read_bytes())

    def feedback_service(self, first, second):
        service = object.__new__(QQVideoRequests)
        service.monotonic = lambda: 0.0
        service.collector = SimpleNamespace(ffmpeg='ffmpeg')
        service.feedback_engine_factory = (lambda *, timeout: first) if first else None
        service.feedback_fallback_factory = (lambda *, timeout: second) if second else None
        return service

    def run_feedback(self, service):
        report = {'model_request_ids': []}
        notes = lambda response, evidence, allow_screenshot: dict(status='extracted', video_notes='notes')
        with patch.object(qq_request, 'feedback_data', lambda report, request: ({}, [])), \
                patch.object(qq_request, 'validate_feedback', notes):
            service.add_feedback('r' * 64, {'question': '?'}, report, deadline=120.0)
        return report

    def test_refused_first_account_reports_account_profile_and_provider_code(self):
        calls = QQCallStore(self.database)
        first = self.engine(calls, Client(refused()), self.key, 'video_selection_profile')
        second = self.engine(calls, Client(), self.other, 'claude_video_profile')
        report = self.run_feedback(self.feedback_service(first, second))
        self.assertEqual(report['synthesis_status'], 'completed')
        self.assertEqual(report['summary_failovers'], ['provider_http_403'])
        report['calls'] = first.role_events_for(report['model_request_ids'])
        diagnostics = finalize_diagnostics(report)
        refused_id = report['model_request_ids'][0]
        self.assertEqual(diagnostics, {
            'stage': 'synthesize_video', 'http_status': 403, 'provider_code': 'NO_ELIGIBLE_API_KEY_GROUP',
            'account': key_fingerprint(self.key), 'profile': 'video_selection_profile',
            'model_request_ids': [refused_id], 'failovers': ['provider_http_403']})
        encoded = json.dumps(diagnostics)
        self.assertLess(len(encoded.encode()), 1000)
        self.assertNotIn('http://', encoded)
        self.assertNotIn('https://', encoded)
        self.assertNotIn(SECRET, json.dumps(report))
        # The second account's successful call is recorded under its own fingerprint.
        accounts = {call['account'] for call in report['calls']}
        self.assertEqual(accounts, {key_fingerprint(self.key), key_fingerprint(self.other)})

    def test_healthy_first_account_has_no_diagnostics(self):
        calls = QQCallStore(self.database)
        first = self.engine(calls, Client(), self.key, 'video_selection_profile')
        report = self.run_feedback(self.feedback_service(first, None))
        report['calls'] = first.role_events_for(report['model_request_ids'])
        self.assertIsNone(finalize_diagnostics(report))
        self.assertNotIn('diagnostics', report)


class DiagnosticBoundsTests(unittest.TestCase):
    def test_only_short_identifiers_and_below_one_kilobyte(self):
        failure = RuntimeError('see https://relay.example.invalid/v1 for details')
        failure.http_status = 403
        failure.provider_code = 'https://relay.example.invalid/not-a-code'
        failure.account = 'acct-abcdef'
        failure.request_ids = tuple('bili-model-video-observe-' + str(i) * 32 for i in range(10))
        report = {'summary_failovers': ['provider_http_403'] * 20}
        note_diagnostics(report, 'observe_media', failure)
        diagnostics = finalize_diagnostics(report)
        encoded = json.dumps(diagnostics)
        self.assertLess(len(encoded.encode()), 1000)
        self.assertNotIn('relay.example', encoded)
        self.assertNotIn('provider_code', diagnostics)
        self.assertEqual(diagnostics['account'], 'acct-abcdef')
        self.assertLessEqual(len(diagnostics['model_request_ids']), 6)

    def test_failed_call_after_routing_failover_creates_diagnostics(self):
        result = {'calls': [
            dict(id='bili-model-video-observe-a', state='failed', purpose='video-observe', http_status=403,
                 provider_code='NO_ELIGIBLE_API_KEY_GROUP', account='acct-111111', profile='qq_video_sol_profile'),
            dict(id='bili-model-video-observe-b', state='completed', purpose='video-observe')]}
        self.assertEqual(finalize_diagnostics(result), {
            'stage': 'observe_media', 'http_status': 403, 'provider_code': 'NO_ELIGIBLE_API_KEY_GROUP',
            'account': 'acct-111111', 'profile': 'qq_video_sol_profile',
            'model_request_ids': ['bili-model-video-observe-a']})


class ViewDiagnosticsTests(unittest.TestCase):
    """End-to-end view() through the offline harness used by test_qq_video_request."""

    def setUp(self):
        import test_qq_video_request as harness
        self.harness = harness.QQVideoRequestTests('test_valid_observation_without_usage_still_enters_native_memory')
        self.harness.setUp()
        self.addCleanup(self.harness.tearDown)
        tag_engine(self.harness.engine, account='acct-0a0a0a', profile='provider_profile')

    def view(self, *, failure=None, disabled=False):
        self.harness.client.failure = failure
        identity = hashlib.sha256(repr((failure, disabled)).encode()).hexdigest()
        if not disabled:
            return self.harness.service.view(identity, self.harness.url)
        with patch.object(qq_request, 'note_diagnostics', lambda *args: {}), \
                patch.object(qq_request, 'finalize_diagnostics', lambda result: None):
            return self.harness.service.view(identity, self.harness.url)

    def test_success_has_no_diagnostics_and_unchanged_keys(self):
        result = self.view()
        self.assertEqual(result['status'], 'observed')
        self.assertNotIn('diagnostics', result)
        self.assertEqual(set(result), set(self.view(disabled=True)))
        self.assertEqual(result['calls'][0]['account'], 'acct-0a0a0a')
        self.assertEqual(result['calls'][0]['profile'], 'provider_profile')

    def test_refused_observation_keeps_existing_keys_and_adds_diagnostics(self):
        from bili_companion.cognition.gateway import CognitionUnavailable

        def failure():
            error = CognitionUnavailable('provider_http_403')
            error.http_status = 403
            error.provider_code = 'NO_ELIGIBLE_API_KEY_GROUP'
            return error
        baseline = self.view(failure=failure(), disabled=True)
        result = self.view(failure=failure())
        self.assertEqual(set(result) - {'diagnostics'}, set(baseline))
        for key in ('error', 'error_detail', 'http_status', 'error_features', 'status', 'error_stage'):
            self.assertEqual(result[key], baseline[key])
        diagnostics = result['diagnostics']
        self.assertEqual(diagnostics['stage'], 'observe_media')
        self.assertEqual(diagnostics['http_status'], 403)
        self.assertEqual(diagnostics['provider_code'], 'NO_ELIGIBLE_API_KEY_GROUP')
        self.assertEqual((diagnostics['account'], diagnostics['profile']), ('acct-0a0a0a', 'provider_profile'))
        self.assertTrue(set(diagnostics['model_request_ids']) <= set(result['model_request_ids']))
        self.assertLess(len(json.dumps(diagnostics).encode()), 1000)

    def test_initialize_failure_on_stdout_keeps_keys_and_names_the_stage(self):
        out = io.StringIO()
        argv = ['qq_request', '--config', str(Path(self.harness.root) / 'missing.json'),
                '--request-id', 'r' * 64, '--url', 'BV1234567890', '--timeout', '30']
        with patch('sys.argv', argv), patch('signal.signal'), patch('signal.setitimer'), redirect_stdout(out):
            qq_request.main()
        printed = json.loads(out.getvalue())
        self.assertEqual({k: printed[k] for k in ('error', 'error_type', 'error_stage')},
                         {'error': 'QQ_VIDEO_SERVICE_UNAVAILABLE', 'error_type': 'FileNotFoundError',
                          'error_stage': 'initialize'})
        self.assertEqual(printed['diagnostics'], {'stage': 'initialize'})


if __name__ == '__main__':
    unittest.main()
