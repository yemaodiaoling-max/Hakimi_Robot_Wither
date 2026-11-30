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
    para = (
        '研究团队公开了新一代推理与长上下文架构细节，通过改进注意力稀疏路由与分块 KV Cache 管理，'
        '在同等显存预算下显著降低了长序列解码延迟，并保持代码生成与数学推导精度稳定。'
        '工程侧同时发布了量化校准脚本、基准评测集以及兼容主流推理引擎的内核实现。'
    )
    return {
        'day': day,
        'issue': issue,
        'title': '稀疏推理与开源大模型新进展',
        'subtitle': '长上下文加速、端侧芯片架构与多模态基准深度观察',
        'editors_note': '早安呀，今天是美东早八点的技术雷达时间。过去24小时开源社区与算力底层都有不少干货，我把真正值得读的进展整理成两到三页带你看一遍。',
        'lead_story': {
            'tag': '今日头版',
            'headline': '新一代开源推理引擎实现长上下文显存占用减半',
            'source': 'Hugging Face Blog',
            'summary': para + '\n\n' + para + ' 社区实测表明，在 128K 上下文吞吐场景下，单卡批处理吞吐提升接近两倍。',
            'takeaway': '长上下文的瓶颈正从模型权重容量转向 KV Cache 带宽与调度粒度，这类系统级优化对本地部署和 Agent 长程任务最解渴。',
        },
        'ai_frontiers': [
            {'tag': '大模型', 'headline': '开放权重推理模型公布训练后强化学习细节', 'source': 'arXiv', 'body': para},
            {'tag': 'Agent', 'headline': '工具调用评测基准新增多步错误恢复与隔离沙箱指标', 'source': 'Hacker News', 'body': para},
            {'tag': '多模态', 'headline': '轻量级视觉语言模型在图表解析上刷新端侧纪录', 'source': 'Google AI Blog', 'body': para},
        ],
        'tech_radar': [
            {'tag': '芯片架构', 'headline': '高带宽内存封装新方案提升 AI 加速器片间互联密度', 'source': 'Ars Technica', 'body': para},
            {'tag': '编译器', 'headline': '开源 MLIR 后端新增对 FP8 混合精度融合算子的原生支持', 'source': 'GitHub', 'body': para},
            {'tag': '存储系统', 'headline': '分布式向量检索引入自适应量化索引降低冷数据读取抖动', 'source': '机器之心', 'body': para},
        ],
        'paper_spotlight': {
            'title': 'Dynamic Sparse KV Routing for Long-Horizon Reasoning',
            'source': 'arXiv cs.CL',
            'problem': '自回归长链推理中 KV Cache 随步数线性膨胀，导致显存带宽成为首要瓶颈。',
            'method': '提出基于历史注意力熵与查询聚类门控的块级动态保留策略，在推理过程中实时合并低贡献缓存块。',
            'value': '无需重新预训练即可即插即用，在长数学证明和代码库级问答上几乎无损保持准确率。',
        },
        'quick_bytes': [
            {'headline': 'Python 异步生态发布零拷贝管道补丁', 'source': 'Hacker News', 'note': '在高并发流式日志场景下减少约两成内存分配开销。'},
            {'headline': '开源代码编辑器增强本地模型补全延迟监控', 'source': '少数派', 'note': '新增首字延迟与缓存命中率可视化面板。'},
            {'headline': 'WebGPU 计算着色器矩阵乘基准更新', 'source': 'Ars Technica', 'note': '浏览器端小参数模型推理速度进一步逼近原生后端。'},
            {'headline': '新版语音降噪模型开放 ONNX 权重', 'source': 'Hugging Face', 'note': '针对多人会议混响场景优化，可在 CPU 实时运行。'},
        ],
        'closing_note': '以上内容均整理自公开技术博客、论文预印本与开发者社区动态，仅供工程与研究参考；如果某条技术细节需要继续深挖，随时叫我展开看。',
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
        with pymupdf.open(pdf_path) as doc:
            rect = doc[0].rect
            self.assertAlmostEqual(rect.width, 595.28, delta=3.0)
            self.assertAlmostEqual(rect.height, 841.89, delta=3.0)
            self.assertEqual(len(doc), saved['pdf_pages'])
        read_back = store.read_report(self.base)
        self.assertEqual(read_back['day'], '2026-11-30')
        self.assertIn('稀疏推理与开源大模型新进展', read_back['text'])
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
