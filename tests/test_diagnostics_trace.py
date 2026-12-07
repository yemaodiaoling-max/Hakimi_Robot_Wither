"""Tool-call logging in the Vertex loop, out-of-band ``_diagnostics`` and the ``hakimi trace`` timeline."""
import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from hakimi.bridge.turn_coordinator import TurnCoordinator
from hakimi.core.tool_log import clean_diagnostics, short_code
from hakimi.models.vertex_session import VertexSession
from hakimi.ops import trace
from hakimi.tools import bilibili_video
from test_drawing_qq import message, turn


def call(name, **arguments):
    return {'functionCall': {'name': name, 'args': arguments}}


def candidate(*parts):
    return {'candidates': [{'content': {'role': 'model', 'parts': list(parts)}, 'finishReason': 'STOP'}]}


class VertexToolLogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.coordinator = TurnCoordinator(self.base)

    def lines(self):
        path = self.base / 'state/tool_calls.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def run_turn(self, responses, outputs):
        self.assertTrue(self.coordinator.publish(turn(message('看看这个')))['accepted'])
        claim = self.coordinator.claim_primary()
        session = VertexSession([], self.base, {}, transport=Mock(side_effect=responses), image_loader=lambda _: [])

        def tool(name, arguments, claim, timeout):
            if name == 'reply.send':
                return {'ok': self.coordinator.submit_reply(claim['token'], [arguments['text']], 'gemini')['accepted']}
            if name == 'reply.skip':
                return {'ok': self.coordinator.complete(claim['token'])}
            output = outputs[name]
            if isinstance(output, BaseException):
                raise output
            return dict(output)

        session.tool_runner = tool
        answer = session.generate('诊断测试', self.coordinator, claim)
        return answer, session.transport, claim

    def test_one_line_per_call_without_arguments_and_diagnostics_kept_from_the_model(self):
        answer, transport, claim = self.run_turn([
            candidate(call('time.now', zone='SECRET-ARGUMENT'),
                      call('web.search', query='秘密的搜索词'),
                      call('memory.recall', person='某人')),
            candidate({'text': '好的'}),
        ], {
            'time.now': {'ok': True, 'now': '12:00'},
            'web.search': {'error': 'web_request_failed',
                           '_diagnostics': {'stage': 'upstream', 'http_status': 403, 'provider_code': 'NO_KEY',
                                            'failovers': ['line-a', 'line b'], 'note': '一段 不该 记录的 文本',
                                            'nested': {'x': 1}}},
            'memory.recall': {'error': '这是一段中文的错误说明'},
        })
        self.assertEqual(answer['status'], 'SUCCESS')
        rows = self.lines()
        self.assertEqual([row['tool'] for row in rows], ['time.now', 'web.search', 'memory.recall'])
        self.assertEqual([row['status'] for row in rows], ['ok', 'error', 'error'])
        self.assertNotIn('error', rows[0])
        self.assertEqual(rows[1]['error'], 'web_request_failed')
        self.assertEqual(rows[2]['error'], 'other')
        trigger = claim.get('trigger_id') or claim['payload'].get('trigger_id')
        for row in rows:
            self.assertEqual(row['trigger_id'], trigger)
            self.assertIsInstance(row['elapsed_ms'], int)
        self.assertEqual(rows[1]['diagnostics'], {'stage': 'upstream', 'http_status': 403, 'provider_code': 'NO_KEY',
                                                  'failovers': ['line-a', 'other'], 'note': 'other'})
        raw = (self.base / 'state/tool_calls.jsonl').read_text()
        for secret in ('SECRET-ARGUMENT', '秘密', '某人', '12:00', '中文'):
            self.assertNotIn(secret, raw)
        responses = transport.call_args_list[1].args[0]['contents'][-1]['parts']
        search = next(p['functionResponse'] for p in responses if p['functionResponse']['name'] == 'web.search')
        self.assertNotIn('_diagnostics', json.dumps(search))
        self.assertEqual(search['response']['error'], 'web_request_failed')

    def test_tool_exception_is_logged_once(self):
        with contextlib.suppress(Exception):  # the turn's own error handling is unchanged
            self.run_turn([candidate(call('time.now'))], {'time.now': RuntimeError('vertex_turn_ownership_lost')})
        rows = self.lines()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['tool'], rows[0]['status'], rows[0]['error']),
                         ('time.now', 'error', 'vertex_turn_ownership_lost'))

    def test_members_mention_is_logged_by_the_loop_only(self):
        session = VertexSession([], self.base, {})
        with patch('hakimi.chat.member_mentions.mention', return_value={'ok': True, 'sent': True}):
            result = session._tool('members.mention', {'name': 'x'}, {'token': 't', 'payload': {}}, 5)
        self.assertEqual(result, {'ok': True, 'sent': True})
        self.assertEqual(self.lines(), [])

    def test_cli_tools_run_from_the_loop_skip_their_own_line(self):
        session = VertexSession([], self.base, {})
        seen = []

        def run(command, **kwargs):
            seen.append(kwargs['env'].get('HAKIMI_TOOL_CALL_LOGGED'))
            return Mock(returncode=0, stdout='{}', stderr='')

        claim = {'token': 't', 'payload': {'session_key': 'group:1'}}
        with patch('hakimi.models.vertex_session.subprocess.run', side_effect=run):
            session._tool('time.now', {}, claim, 5)
            session._tool_call_logged = True
            session._tool('time.now', {}, claim, 5)
        self.assertEqual(seen, [None, '1'])

    def test_logging_failure_never_reaches_the_turn(self):
        session = VertexSession([], self.base, {})
        with patch('hakimi.core.tool_log.log_tool_call', side_effect=ValueError('broken')):
            session._log_turn_tool('time.now', 'ok', {'payload': None}, 0.0)


class DiagnosticsCleaningTests(unittest.TestCase):
    def test_short_code_and_size_cap(self):
        self.assertEqual(short_code('provider_http_403'), 'provider_http_403')
        self.assertEqual(short_code('有空格 的 文本'), 'other')
        self.assertEqual(short_code(None), 'other')
        cleaned = clean_diagnostics({f'k{i}': 'v' * 100 for i in range(40)})
        self.assertLessEqual(len(json.dumps(cleaned)), 1024)
        self.assertIsNone(clean_diagnostics('not a dict'))

    def test_video_process_failures_and_companion_diagnostics(self):
        diagnostics = {'stage': 'summary', 'http_status': 403, 'provider_code': 'NO_ELIGIBLE_API_KEY_GROUP',
                       'account': 'acct-1a2b3c', 'model_request_ids': ['m-1', 'm-2']}
        cases = [
            (3, json.dumps({'error': 'x', 'diagnostics': diagnostics}).encode(), 'nonzero_exit'),
            (0, b'{' + b' ' * (1024 * 1024 + 1) + b'}', 'oversize_stdout'),
            (0, b'not json', 'invalid_result'),
        ]
        for code, stdout, stage in cases:
            process = Mock(returncode=code)
            process.communicate.return_value = (stdout, b'')
            with patch.object(bilibili_video.subprocess, 'Popen', return_value=process):
                report = bilibili_video._view_process(['x'], {}, {}, 10, None, '/missing', 'a' * 64, 'u')
            self.assertEqual(report['error'], 'QQ_VIDEO_SERVICE_UNAVAILABLE')
            self.assertEqual(report['_diagnostics']['stage'], stage)
            self.assertEqual(report['_diagnostics']['request'], 'a' * 12)
        process = Mock(returncode=3)
        process.communicate.return_value = (cases[0][1], b'')
        with patch.object(bilibili_video.subprocess, 'Popen', return_value=process):
            report = bilibili_video._view_process(['x'], {}, {}, 10, None, '/missing', 'a' * 64, 'u')
        self.assertEqual(report['_diagnostics']['exit_code'], 3)
        self.assertEqual(report['_diagnostics']['companion_stage'], 'summary')
        self.assertEqual(report['_diagnostics']['provider_code'], 'NO_ELIGIBLE_API_KEY_GROUP')

        ok = {'status': 'partial', 'feedback': {'status': 'unavailable', 'video_notes': '', 'error': 'provider_http_403'},
              'diagnostics': diagnostics}
        process = Mock(returncode=0)
        process.communicate.return_value = (json.dumps(ok).encode(), b'')
        with patch.object(bilibili_video.subprocess, 'Popen', return_value=process):
            report = bilibili_video._view_process(['x'], {}, {}, 10, None, '/missing', 'b' * 64, 'u')
        self.assertEqual(report['_diagnostics']['stage'], 'summary')
        self.assertEqual(report['_diagnostics']['feedback_error'], 'provider_http_403')
        self.assertEqual(report['_diagnostics']['model_request_ids'], ['m-1', 'm-2'])
        brief = json.dumps(bilibili_video.brief(report))
        self.assertNotIn('diagnostics', brief)
        self.assertNotIn('acct-', brief)


class TraceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runtime = self.root / 'official_test_runtime'
        for state in (self.root / 'state', self.runtime / 'state'):
            state.mkdir(parents=True)
        self.gateway = self.root / 'gateway'
        self.gateway.mkdir()
        self.companion = self.root / 'companion'
        self.companion.mkdir()

    def write(self, path, *rows):
        path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows), encoding='utf-8')

    def run_trace(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = trace.main(['--root', str(self.root), '--gateway', str(self.gateway),
                               '--companion-state', str(self.companion), '--json', *argv])
        return code, json.loads(out.getvalue())

    def test_two_sources_merge_in_time_order_without_private_fields(self):
        trigger = 'f' * 32
        self.write(self.runtime / 'state/tool_calls.jsonl',
                   dict(at=1000.5, tool='video.watch', status='ok', trigger_id=trigger, elapsed_ms=900,
                        diagnostics={'stage': 'summary', 'http_status': 403}),
                   dict(at=5000.0, tool='reply.send', status='ok', trigger_id='e' * 32))
        self.write(self.root / 'state/task_model_routing.jsonl',
                   dict(at=1000.0, trigger_id=trigger, session_key='group:123456', selected_model='m-1',
                        reason='routine_default', reply_target_message_id='999',
                        actual_requests=[{'request_id': 'r' * 32, 'model': 'm-1', 'provider': 'vertex'}]),
                   dict(at=1001.0, trigger_id=trigger, session_key='group:123456', selected_model='m-1',
                        reason='private text here', actual_requests=[]))
        code, result = self.run_trace('--at', '1000.7', '--window', '1m')
        self.assertEqual(code, 0)
        events = result['events']
        self.assertEqual([(e['source'], e['at']) for e in events],
                         [('root:routing', 1000.0), ('tool', 1000.5), ('root:routing', 1001.0)])
        self.assertEqual(events[1]['diag.http_status'], 403)
        self.assertEqual(events[2]['reason'], 'other')
        dumped = json.dumps(result)
        for private in ('123456', 'group:', '999', 'private text'):
            self.assertNotIn(private, dumped)
        self.assertTrue(any('skip gateway' in note for note in result['notes']))

    def test_trigger_links_gateway_and_companion_and_drops_other_turns(self):
        trigger = 'a' * 32
        self.write(self.runtime / 'state/tool_calls.jsonl',
                   dict(at=2000.0, tool='video.watch', status='ok', trigger_id=trigger,
                        diagnostics={'request': 'c' * 12}),
                   dict(at=2001.0, tool='reply.send', status='ok', trigger_id='b' * 32))
        self.write(self.root / 'state/task_model_routing.jsonl',
                   dict(at=2010.0, trigger_id=trigger, actual_requests=[{'request_id': 'g' * 32, 'model': 'm'}]))
        self.write(self.gateway / 'gateway_receipts.jsonl',
                   dict(at='1970-01-01T00:33:31+00:00', request_id='g' * 32, model='m', http_status=200),
                   dict(at='1970-01-01T00:33:32+00:00', request_id='h' * 32, model='m', http_status=200))
        with sqlite3.connect(self.companion / 'qq_requests.sqlite3') as db:
            db.execute('CREATE TABLE qq_requests (id TEXT PRIMARY KEY, url_hash TEXT, state TEXT, created REAL,'
                       ' updated REAL, result TEXT)')
            db.execute('CREATE TABLE qq_model_calls (id TEXT PRIMARY KEY, owner TEXT, model TEXT, role TEXT,'
                       ' purpose TEXT, state TEXT, started REAL, finished REAL, error_code TEXT,'
                       ' http_status INTEGER, provider_code TEXT)')
            for ident in ('c' * 64, 'd' * 64):
                db.execute('INSERT INTO qq_requests VALUES (?,?,?,?,?,?)',
                           (ident, 'x', 'partial', 2002.0, 2005.0,
                            json.dumps({'status': 'partial', 'url': 'https://example.invalid/v',
                                        'feedback': {'error': 'provider_http_403', 'video_notes': '正文'}})))
                db.execute('INSERT INTO qq_model_calls VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                           ('call-' + ident[:6], ident, 'm', 'supervisor', 'video-qq-summary', 'failed',
                            2003.0, 2003.5, 'provider_http_403', 403, 'NO_KEY'))
        code, result = self.run_trace('--trigger', trigger)
        self.assertEqual(code, 0)
        sources = [(e['source'], e.get('request')) for e in result['events']]
        self.assertEqual(sources, [('tool', None), ('companion.request', 'c' * 12),
                                   ('companion.call', 'c' * 12), ('companion.request', 'c' * 12),
                                   ('root:routing', None), ('gateway', 'g' * 8)])
        self.assertEqual(result['events'][2]['http_status'], 403)
        dumped = json.dumps(result, ensure_ascii=False)
        self.assertNotIn('example.invalid', dumped)
        self.assertNotIn('正文', dumped)
        self.assertNotIn('b' * 12, dumped)

    def test_at_accepts_local_time_and_unknown_trigger_returns_nonzero(self):
        self.assertEqual(trace.parse_at('1970-01-01 00:10', trace._zone('UTC')), 600.0)
        self.assertEqual(trace.parse_window('90s'), 90)
        self.assertEqual(trace.parse_window('10m'), 600)
        code, result = self.run_trace('--trigger', 'z' * 32)
        self.assertEqual(code, 1)
        self.assertEqual(result['events'], [])


if __name__ == '__main__':
    unittest.main()
