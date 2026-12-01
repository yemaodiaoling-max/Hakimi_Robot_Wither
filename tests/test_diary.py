from datetime import datetime
import json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from hakimi.features.diary_store import save,read_entry,memory,export_spec,submit_export,folder
from hakimi.bridge.turn_coordinator import TurnCoordinator
from hakimi.bridge.delivery_guard import DeliveryGuard
from hakimi.models.fallback_runner import parse_response,FallbackError

class DiaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=Path(__file__).parent);self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name).resolve();(self.base/'state').mkdir()
        self.c=TurnCoordinator(self.base)

    def test_original_and_monthly_are_full_and_second_save_cannot_rewrite(self):
        text='SOURCE_ORIGINAL\n\n第二节，原文✨'
        save(self.base,'2026-10-26','标题',text,'夜色','gemini')
        save(self.base,'2026-10-26','不能覆盖','CHANGED','日出','dsh')
        self.assertEqual(read_entry(self.base,'2026-10-26')['text'],text)
        self.assertEqual((folder(self.base)/'2026-10-26/original.md').read_bytes(),text.encode())
        self.assertIn(text,(folder(self.base)/'monthly/2026-10.md').read_text(encoding='utf-8'))
        self.assertEqual(memory(self.base,'日记')[0]['day'],'2026-10-26')

    def test_dates_and_dsh_request_have_no_new_tool_authority(self):
        with self.assertRaises(ValueError):export_spec({'until':'../secret'})
        with self.assertRaises(ValueError):export_spec({'until':'2026-10-26','since':'2026-10-27'})
        self.assertEqual(parse_response('{"action":"reply","text":"","diary_export":{"until":"2026-10-26"}}')['diary_export']['until'],'2026-10-26')
        with self.assertRaises(FallbackError):parse_response('{"action":"reply","text":"","diary_export":{"file":"secret"}}')

    def test_pdf_exists_until_ack_and_is_deleted_after_delivery(self):
        save(self.base,'2026-10-26','标题','SOURCE_ORIGINAL','夜色','gemini')
        self.c.publish({'session_key':'group:123','trigger_id':'diary-test','recent_context_messages':[{'text':'发日记'}]})
        claim=self.c.claim_primary()
        guard=DeliveryGuard(self.base/'state/delivery_state.json',self.base/'state/outbox.jsonl')
        def compile_test(rows,outdir,title):
            path=Path(outdir)/'diary.pdf';path.write_bytes(b'%PDF-test');return path
        with patch('diary_latex.compile_pdf',side_effect=compile_test):
            result=submit_export(self.c,claim['token'],'gemini',{'until':'2026-10-26'},self.base)
        self.assertTrue(result['accepted'])
        files=list((self.base/'state/outgoing_files/group_123').glob('*.pdf'));self.assertEqual(len(files),1)
        self.assertIsNotNone(guard.next_message());guard.begin_attempt();guard.finish_attempt('offline')
        self.assertTrue(files[0].exists())
        guard.begin_attempt();guard.finish_attempt('success')
        self.assertFalse(files[0].exists())
        receipt=json.loads((self.base/'state/diary_receipts'/f"{result['reply_id']}.json").read_text())
        self.assertEqual(receipt['status'],'delivered')


class DiaryDailyResilienceTests(unittest.TestCase):
    def _sample_reply(self):
        payload = json.dumps({
            'title': '测试标题',
            'text': '测试正文第一段。\n\n第二段猫系观察。',
            'image_prompt': '紫色长发猫耳少女坐在窗边看夜空。',
        }, ensure_ascii=False)
        return {'candidates': [{'content': {'role': 'model', 'parts': [{'text': payload}]}}]}

    def test_antigravity_timeout_retries_then_falls_back_to_vertex(self):
        from hakimi.features import diary_daily
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp).resolve()
            (root / 'state').mkdir()
            (root / 'antigravity_tasks.json').write_text(json.dumps({'diary': 'gemini-4-neon-medium'}), encoding='utf-8')
            route = unittest.mock.Mock(enabled=True, model='gemini-4-hydrogen')
            route.client_environment.side_effect = lambda env: dict(env)
            with patch.dict('os.environ', {'HAKIMI_ROOT': str(root)}), \
                    patch.object(diary_daily, 'ROOT', root), \
                    patch('hakimi.features.diary_daily.diary_material', return_value=[]), \
                    patch('hakimi.models.provider_health.availability', return_value={'mode': 'auto', 'fast': False, 'user_paused': False}), \
                    patch('hakimi.models.antigravity_tasks.diary_text', side_effect=TimeoutError('timed out')) as agy, \
                    patch('hakimi.features.diary_daily.time.sleep') as sleeper, \
                    patch('hakimi.models.vertex_route.load', return_value=route), \
                    patch('hakimi.models.vertex_route.enforce_primary'), \
                    patch('hakimi.models.vertex_session.VertexSession._request', return_value=self._sample_reply()) as req, \
                    patch('hakimi.models.fallback_runner.run_fallback', side_effect=AssertionError('must not reach dsh')):
                res = diary_daily.generate('2026-11-30')
            self.assertEqual(res['status'], 'awaiting_art')
            self.assertEqual(res['provider'], 'gemini')
            self.assertEqual([c.args[2] for c in agy.call_args_list], [180, 150])
            sleeper.assert_called_once_with(3)
            self.assertEqual(req.call_count, 1)
            self.assertEqual(read_entry(root, '2026-11-30')['provider'], 'gemini')

    def test_antigravity_permanent_error_skips_second_attempt_and_falls_back_to_vertex(self):
        from hakimi.features import diary_daily
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp).resolve()
            (root / 'state').mkdir()
            (root / 'antigravity_tasks.json').write_text(json.dumps({'diary': 'gemini-4-neon-medium'}), encoding='utf-8')
            route = unittest.mock.Mock(enabled=True, model='gemini-4-hydrogen')
            route.client_environment.side_effect = lambda env: dict(env)
            with patch.dict('os.environ', {'HAKIMI_ROOT': str(root)}), \
                    patch.object(diary_daily, 'ROOT', root), \
                    patch('hakimi.features.diary_daily.diary_material', return_value=[]), \
                    patch('hakimi.models.provider_health.availability', return_value={'mode': 'auto', 'fast': False, 'user_paused': False}), \
                    patch('hakimi.models.antigravity_tasks.diary_text', side_effect=RuntimeError('antigravity_login_required')) as agy, \
                    patch('hakimi.features.diary_daily.time.sleep') as sleeper, \
                    patch('hakimi.models.vertex_route.load', return_value=route), \
                    patch('hakimi.models.vertex_route.enforce_primary'), \
                    patch('hakimi.models.vertex_session.VertexSession._request', return_value=self._sample_reply()):
                res = diary_daily.generate('2026-11-30')
            self.assertEqual(res['provider'], 'gemini')
            self.assertEqual(agy.call_count, 1)
            sleeper.assert_not_called()

    def test_daily_window_covers_retry_hours_and_force_overrides_window(self):
        from hakimi.features import diary_daily
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp).resolve()
            (root / 'state').mkdir()
            with patch.object(diary_daily, 'ROOT', root), \
                    patch.object(diary_daily, 'generate', return_value={'status': 'awaiting_art', 'day': '2026-11-30'}) as gen:
                self.assertEqual(diary_daily.daily(datetime(2026, 11, 30, 22, 29, tzinfo=diary_daily.ZONE)), {'status': 'outside_window'})
                self.assertEqual(diary_daily.daily(datetime(2026, 12, 1, 0, 0, tzinfo=diary_daily.ZONE)), {'status': 'outside_window'})
                self.assertEqual(diary_daily.daily(datetime(2026, 11, 30, 23, 45, tzinfo=diary_daily.ZONE))['day'], '2026-11-30')
                self.assertEqual(diary_daily.daily(datetime(2026, 12, 1, 0, 5, tzinfo=diary_daily.ZONE), force=True, day='2026-11-30')['day'], '2026-11-30')
            self.assertEqual([c.args[0] for c in gen.call_args_list], ['2026-11-30', '2026-11-30'])

if __name__=='__main__':unittest.main()
