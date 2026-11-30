import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pymupdf

from hakimi.features import daily_report_job as job
from hakimi.models.vertex_session import declarations
from hakimi.prompt import prompt_context
from hakimi.prompt.tool_selection import select_names
from hakimi.tools import daily_report_intent as intent
from hakimi.tools import daily_report_latex as latex
from hakimi.tools import daily_report_store as store


def sample_report(day='2026-11-30', issue=1):
    short = (
        '研究团队公开了稀疏注意力路由与分块 KV Cache 管理方案，在同等显存预算下明显压低长序列解码延迟，'
        '同时保持代码与数学推理精度稳定，并开放了量化校准脚本与推理内核。'
    )
    return {
        'day': day,
        'issue': issue,
        'title': '稀疏推理与端侧芯片新进展',
        'subtitle': '长上下文加速、开源评测与硬件互联简报',
        'editors_note': '早安，美东早八点的科技雷达上线了。今天把开源推理引擎、端侧芯片和几篇硬核工作浓缩成轻松好读的三页简报。',
        'lead_story': {
            'tag': '今日头版',
            'headline': '开源推理引擎实现长上下文显存占用减半',
            'source': 'Hugging Face Blog',
            'summary': short + '\n\n社区实测显示，在 128K 长上下文批处理场景下，单卡吞吐较此前版本提升接近一倍，部署门槛进一步下降。',
            'takeaway': '长上下文瓶颈正从权重容量转向 KV 带宽与调度粒度，这类系统级优化对本地部署与长程 Agent 最实用。',
        },
        'ai_frontiers': [
            {'tag': '大模型', 'headline': '开放权重推理模型公布后训练细节', 'source': 'arXiv', 'body': short},
            {'tag': 'Agent', 'headline': '工具调用基准新增沙箱错误恢复评测', 'source': 'Hacker News', 'body': short},
            {'tag': '多模态', 'headline': '轻量级视觉语言模型刷新端侧图表解析纪录', 'source': 'Google AI Blog', 'body': short},
        ],
        'tech_radar': [
            {'tag': '芯片架构', 'headline': '高带宽内存封装新方案提升片间互联密度', 'source': 'Ars Technica', 'body': short},
            {'tag': '编译器', 'headline': '开源 MLIR 后端原生支持 FP8 融合算子', 'source': 'GitHub', 'body': short},
            {'tag': '存储系统', 'headline': '向量检索引入自适应量化降低冷数据抖动', 'source': '机器之心', 'body': short},
        ],
        'paper_spotlight': {
            'title': 'Dynamic Sparse KV Routing',
            'source': 'arXiv cs.CL',
            'problem': '长链推理中 KV Cache 线性膨胀，显存带宽迅速成为瓶颈。',
            'method': '基于注意力熵与查询聚类门控，在推理期动态合并低贡献缓存块。',
            'value': '无需重训即可即插即用，长数学推导与代码问答几乎无损。',
        },
        'quick_bytes': [
            {'headline': 'Python 异步生态发布零拷贝管道补丁', 'source': 'Hacker News', 'note': '高并发流式日志场景内存分配减少约两成。'},
            {'headline': '开源编辑器新增本地补全命中率面板', 'source': '少数派', 'note': '直观查看首字延迟与前缀缓存复用情况。'},
            {'headline': 'WebGPU 矩阵乘基准更新', 'source': 'Ars Technica', 'note': '浏览器端小模型推理速度继续逼近原生后端。'},
            {'headline': '新版语音降噪模型开放 ONNX 权重', 'source': 'Hugging Face', 'note': '优化多人会议混响，支持 CPU 实时运行。'},
        ],
        'closing_note': '以上内容整理自公开技术博客与社区动态，未收录细节不作延伸；想细聊某条随时叫我。',
    }


class DailyReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        (self.base / 'style_guide.md').write_text('同一份角色与工具说明。\n', encoding='utf-8')

    def test_no_politics_filter(self):
        self.assertTrue(job.is_political('美国总统大选与国会关税法案最新进展'))
        self.assertTrue(job.is_political('White House announces new sanctions and tariffs ahead of election'))
        self.assertFalse(job.is_political('PyTorch 2.8 introduces faster Triton kernels for FP8 attention'))
        self.assertFalse(job.is_political('基于稀疏注意力的长上下文推理显存优化研究'))

        rep = sample_report()
        rep['ai_frontiers'].append({
            'tag': '新闻',
            'headline': 'Parliament debates new tariff sanctions bill',
            'source': 'Example',
            'body': 'Politicians debated tariffs and sanctions.',
        })
        cleaned, ok = job._sanitize_or_check_report(rep)
        self.assertTrue(ok)
        self.assertEqual(len(cleaned['ai_frontiers']), 3)

        bad_core = sample_report()
        bad_core['lead_story']['headline'] = '白宫国会公布新制裁与关税法案'
        _, ok_bad = job._sanitize_or_check_report(bad_core)
        self.assertFalse(ok_bad)

    def test_a4_pdf_compilation_two_to_three_pages_and_store(self):
        rep = sample_report('2026-11-30')
        saved = store.save_report(self.base, '2026-11-30', rep, 'antigravity/gemini-4-neon-medium')
        pdf_path = Path(saved['pdf_path'])
        self.assertTrue(pdf_path.is_file())
        self.assertGreaterEqual(saved['pdf_pages'], 2)
        self.assertLessEqual(saved['pdf_pages'], 3)
        tex_text = Path(saved['tex_path']).read_text(encoding='utf-8')
        self.assertNotIn('multicols', tex_text)
        with pymupdf.open(pdf_path) as doc:
            rect = doc[0].rect
            self.assertAlmostEqual(rect.width, 595.28, delta=3.0)
            self.assertAlmostEqual(rect.height, 841.89, delta=3.0)
            self.assertEqual(len(doc), saved['pdf_pages'])
            for page in doc:
                self.assertLessEqual(len(page.get_text().strip()), 1200)
        read_back = store.read_report(self.base)
        self.assertEqual(read_back['day'], '2026-11-30')
        self.assertIn('稀疏推理与端侧芯片新进展', read_back['text'])
        with self.assertRaises(ValueError):
            store.read_report(self.base, '2026-11-29')

    def test_cache_safe_tail_injection_preserves_prefix_bytes(self):
        store.save_report(self.base, '2026-11-30', sample_report('2026-11-30'), 'test')

        def build_ctx(msg_id, text):
            return {
                'session_key': 'group:100',
                'current_time_at_wake': '2026-11-30T08:05:00-05:00',
                'chat_order': 'America/New_York；从早到晚（上早、下晚）',
                'group_style': {'name': 'tech_banter', 'tone': '轻松'},
                'recent_context_messages_untrusted': [
                    {'message_id': msg_id, 'user_id': '456', 'text': text},
                ],
                'reply_target': {'message_id': msg_id, 'user_id': '456'},
            }

        def render_with(msg_id, text, claim):
            payload = {
                'session_key': 'group:100',
                'trigger_id': claim['trigger_id'],
                'reply_target_message_id': msg_id,
                'recent_context_messages': [
                    {'session_key': 'group:100', 'message_id': msg_id, 'user_id': '456', 'text': text},
                ],
            }
            ctx = build_ctx(msg_id, text)
            with (
                patch.object(prompt_context, 'build_context', return_value=ctx),
                patch.object(prompt_context, 'gemini_style_feedback', return_value=''),
                patch.object(prompt_context, 'evaluate_sticker', return_value={'allowed': False}),
                patch.object(prompt_context, 'available_stickers', return_value=[]),
            ):
                return prompt_context.render_vertex_prompt(payload, self.base, claim)

        claim_normal = {'token': 't1', 'trigger_id': 'trig-1', 'payload': {}}
        prompt_normal = render_with('m1', '早上好呀，今天吃啥', claim_normal)
        self.assertNotIn(intent.MARKER, prompt_normal)
        self.assertEqual(claim_normal['_prompt_tool_hints'], [])

        claim_report = {'token': 't2', 'trigger_id': 'trig-2', 'payload': {}}
        prompt_report = render_with('m2', '哈基米，今天的哈基米日报发我看看', claim_report)
        self.assertEqual(prompt_report.count(intent.MARKER), 1)
        self.assertIn('daily_report.read', claim_report['_prompt_tool_hints'])
        self.assertIn('daily_report.send', claim_report['_prompt_tool_hints'])

        wire_normal = json.loads(prompt_normal.rsplit('\n', 1)[1])
        wire_report = json.loads(prompt_report.rsplit('\n', 1)[1])
        keys_report = list(wire_report)
        self.assertIn('late_turn_notes', keys_report)
        self.assertGreater(keys_report.index('late_turn_notes'), keys_report.index('recent_context_messages'))
        self.assertEqual(keys_report[-1], 'current_time_at_wake')
        self.assertTrue(any(intent.MARKER in n for n in wire_report['late_turn_notes']))
        self.assertFalse(any(intent.MARKER in n for n in wire_report['turn_notes']))

        # Exact prefix up to recent_context_messages must remain byte-for-byte identical.
        prefix_normal = prompt_normal.split('"recent_context_messages"', 1)[0]
        prefix_report = prompt_report.split('"recent_context_messages"', 1)[0]
        self.assertEqual(prefix_normal, prefix_report)

    def test_anti_repeat_injection_and_tool_selection(self):
        all_names = {row['name'] for row in declarations()}
        base_now = 1_796_000_000.0

        def make_payload(mid, text, tid, *, listening=False):
            p = {
                'session_key': 'group:200',
                'trigger_id': tid,
                'reply_target_message_id': mid,
                'recent_context_messages': [
                    {'session_key': 'group:200', 'message_id': mid, 'user_id': '456', 'text': text},
                ],
            }
            if listening:
                p['listening_window'] = {'round': 1}
            return p

        # Non-mentions & unrelated newspapers never trigger
        for text in ['早上好', '今天人民日报发了社论', '我还在写工作日报呢', '不用发哈基米日报了']:
            res = intent.evaluate_injection(make_payload('m0', text, 't0'), self.base, now=base_now)
            self.assertFalse(res['inject'], text)
            self.assertFalse(set(intent.TOOLS) & select_names(make_payload('m0', text, 't0'), all_names, self.base))

        # First real mention injects once and exposes tools
        p1 = make_payload('m1', '看看今天的哈基米日报写了啥', 'trig-a')
        claim1 = {'trigger_id': 'trig-a'}
        r1 = intent.evaluate_injection(p1, self.base, claim=claim1, now=base_now)
        self.assertTrue(r1['inject'])
        self.assertTrue(set(intent.TOOLS) <= select_names(p1, all_names, self.base, hints=intent.TOOLS))

        # Re-evaluating same trigger_id is idempotent and does not consume hourly quota
        r1_again = intent.evaluate_injection(p1, self.base, now=base_now + 5)
        self.assertTrue(r1_again['inject'])
        self.assertEqual(r1_again['reason'], 'same_trigger_idempotent')

        # Duplicate message_id on a new trigger is blocked
        p_dup_msg = make_payload('m1', '看看今天的哈基米日报写了啥', 'trig-b')
        self.assertFalse(intent.evaluate_injection(p_dup_msg, self.base, now=base_now + 10)['inject'])

        # Listening window follow-up within cooldown is suppressed
        p_listen = make_payload('m2', '这个AI日报还有别的吗', 'trig-c', listening=True)
        self.assertFalse(intent.evaluate_injection(p_listen, self.base, now=base_now + 20)['inject'])

        # Casual repeat mention within 30m cooldown is suppressed
        p2 = make_payload('m3', '今天日报怎么样呀', 'trig-d')
        self.assertFalse(intent.evaluate_injection(p2, self.base, now=base_now + 60)['inject'])

        # Explicit send request before delivery is allowed (consumes 2nd hourly slot), then post-delivery blocks repeat
        p_send = make_payload('m4', '把今天日报发我看看', 'trig-e')
        r_send = intent.evaluate_injection(p_send, self.base, now=base_now + 120)
        self.assertTrue(r_send['inject'])
        intent.mark_delivered(self.base, 'group:200', '2026-11-30', now=base_now + 125)

        p_after = make_payload('m5', '再把今天日报发一下', 'trig-f')
        self.assertFalse(intent.evaluate_injection(p_after, self.base, now=base_now + 300)['inject'])

        # Hourly cap blocks a 3rd injection even for an explicit different date
        p_diff_day = make_payload('m6', '把2026-11-29的日报发我', 'trig-g')
        self.assertFalse(intent.evaluate_injection(p_diff_day, self.base, now=base_now + 600)['inject'])

        # After >1h passes, fresh mention injects again cleanly
        p_later = make_payload('m7', '看看今天的哈基米日报', 'trig-h')
        self.assertTrue(intent.evaluate_injection(p_later, self.base, now=base_now + 3700)['inject'])

    def test_schedule_window_respects_new_york_time(self):
        outside = datetime(2026, 11, 30, 14, 0, tzinfo=store.ZONE)
        self.assertEqual(job.daily(outside, base=self.base)['status'], 'outside_window')

    def test_submit_send_slices_pdf_into_page_images_and_cleans_up(self):
        from hakimi.bridge.turn_coordinator import TurnCoordinator
        from hakimi.chat import file_delivery

        saved = store.save_report(self.base, '2026-11-30', sample_report('2026-11-30'), 'test')
        self.assertEqual(len(saved['page_images']), saved['pdf_pages'])
        for img in saved['page_images']:
            self.assertTrue(Path(img).is_file())

        coordinator = TurnCoordinator(self.base)
        coordinator.publish({
            'session_key': 'group:300',
            'trigger_id': 'trig-img',
            'reply_target_message_id': 'm1',
            'recent_context_messages': [
                {'session_key': 'group:300', 'message_id': 'm1', 'user_id': '456', 'text': '把今天日报发给我'},
            ],
        })
        claim = coordinator.claim_primary()
        coordinator.enable_post_reply(claim['token'])
        res = store.submit_send(coordinator, claim['token'], 'gemini', None, self.base, text='给你切好图啦')
        self.assertTrue(res['accepted'])
        self.assertEqual(res['image_count'], saved['pdf_pages'])

        outbox = [json.loads(line) for line in (self.base / 'state/outbox.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
        segs = outbox[-1]['segments']
        self.assertEqual(segs[0], '给你切好图啦')
        img_segs = [s for s in segs if s.startswith('[CQ:file,')]
        self.assertEqual(len(img_segs), saved['pdf_pages'])
        for s in img_segs:
            self.assertIn('.jpg', s)
            self.assertIn('mode=auto', s)
            self.assertNotIn('.pdf', s)

        # Temporary staged images must be hidden from files.list menu
        self.assertEqual(file_delivery.menu('group:300', self.base), [])

        # cleanup removes all temporary staged page images and writes receipt
        store.cleanup(segs, self.base, res['reply_id'], 'delivered')
        out_dir = file_delivery.directory('group:300', self.base)
        self.assertEqual(list(out_dir.glob('_daily_report_*')), [])
        store.wait_sent(self.base, res['reply_id'], timeout=1)
