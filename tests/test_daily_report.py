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


    def test_v2_bilingual_fun_columns_and_multiple_hakimi_comments_compile_to_2_to_3_pages(self):
        v2 = {
            'day': '2026-12-04',
            'issue': 6,
            'title': '算力降噪与端侧狂想曲',
            'subtitle': '重磅模型优化与社区鬼才项目同台亮相',
            'editors_note': '早安呀！今天把正经突破和极客整活分开摆盘，既看行业风向也看乐子，哈基米把锋利锐评也管够了。',
            'lead_story': {
                'tag': '今日头版',
                'lang': '英文',
                'headline': '开源推理框架打通端侧长上下文低延迟调度',
                'source': 'OpenAI News / Google AI Blog',
                'summary': (
                    '新发布的推理调度器把长链推理过程中的热点缓存拆分成更细粒度，显著压低首字输出与多轮对话之间的显存峰值。\n\n'
                    '这意味着过去必须上工作站的复杂编码代理流程，现在单张消费级显卡就能稳定跑通日常任务。'
                ),
                'takeaway': '模型参数卷到头之后，真正的甜点红利都藏在显存调度与系统工程里；谁先把本地延迟打下来，谁就先拿到桌面端入口。',
            },
            'ai_frontiers': [
                {
                    'tag': '模型',
                    'lang': '中文',
                    'headline': '轻量级推理模型公布全链路后训练数据集与消融细节',
                    'source': '量子位',
                    'body': '研究团队公开了合成推理题库筛选流程与失败样本配比策略，小尺寸权重在数学与代码纠错上的稳定性明显提高。',
                    'comment': '把踩坑失败样本也坦诚开源，比光放一张刷榜柱状图靠谱得多。',
                },
                {
                    'tag': 'Agent',
                    'lang': '英文',
                    'headline': '多工具沙箱基准新增并发冲突与状态回滚测试',
                    'source': 'TechCrunch AI',
                    'body': '新版评测集不再只看单步函数调用是否拼对参数，而是考察工具超时、文件锁冲突后的自我恢复能力。',
                    'comment': '能写出漂亮初稿不稀奇，搞砸半截还能自己擦屁股的 Agent 才敢放进生产。',
                },
                {
                    'tag': '开源AI',
                    'lang': '英文',
                    'headline': '跨平台视觉编码器发布量化内核，树莓派可跑实时理解',
                    'source': 'Hugging Face Blog',
                    'body': '新版卷积注意力混合架构省掉了冗余投影层，在低功耗嵌入式芯片上维持可接受的视频帧吞吐。',
                    'comment': '硬件买不起新卡的时候，写内核的大神永远是最帅的救火队长。',
                },
            ],
            'fun_picks': [
                {
                    'tag': '极客玩具',
                    'lang': '英文',
                    'headline': '开发者把旧电子墨水价签改造成终端实时监控副屏',
                    'source': 'Hacker News',
                    'body': '作者逆向了超市过期蓝牙价签的刷新指令，只用十几行脚本就把服务器负载和构建状态刷上桌面小屏，续航按月算。',
                    'comment': '功耗低到电池先老化都不一定没电，这才是极客该有的浪漫。',
                },
                {
                    'tag': '奇趣科学',
                    'lang': '中文',
                    'headline': '无水条件下休眠三十年的缓步动物复活机制迎来新解释',
                    'source': 'Solidot 奇客',
                    'body': '实验观测到这类微小生物在彻底脱水时会在细胞内搭建类似玻璃支架的无定形蛋白网络，从而锁死脆性结构。',
                    'comment': '本喵连午觉被吵醒都要哼两声，人家直接睡三十年再重启，服气。',
                },
                {
                    'tag': '硬核折腾',
                    'lang': '中文',
                    'headline': '程序员用纯 CSS 与字体连字机制手搓微型交互谜题游戏',
                    'source': '少数派',
                    'body': '整套状态机不靠一行脚本，全凭复选框伪类选择器与布局切换驱动，在老旧浏览器里也能丝滑通关。',
                    'comment': '虽然没人会这么写需求，但看完就想给他颁一个文艺复兴整活奖。',
                },
            ],
            'paper_spotlight': {
                'title': '为什么更长的思考链有时反而让小模型绕进死胡同',
                'source': 'arXiv cs.CL',
                'problem': '过长的自我验证常让小模型陷入无止境复读与过度怀疑，耗时翻倍却降低准确率。',
                'method': '通过检测思维链中间状态的熵值拐点，提前识别空转循环并及时收束出最终答案。',
                'value': '替本地端侧推理省下大量无效废话，思考长度终于不再等于电费账单长度。',
                'comment': '说白了就是别让猫在猫抓板面前空转咬尾巴，想明白了就赶紧出爪。',
            },
            'quick_bytes': [
                {'headline': '浏览器扩展开放本地 WASM 音频降噪测试', 'source': 'Lobsters', 'lang': '英', 'note': '纯离线处理会议麦克风电流麦，不开云端也够干净。'},
                {'headline': '开源终端复用器支持原生图像协议透传', 'source': '阮一峰博客', 'lang': '中', 'note': 'SSH 里直接预览实验曲线不用再切窗口了，真香。'},
                {'headline': '数学科普刊物整理非周期密铺新反例集合', 'source': 'Quanta Magazine', 'lang': '英', 'note': '几何直觉又被反例敲打了一次，看着像魔术但全是证明。'},
                {'headline': '桌面开源笔记工具上线纯文本双向图谱索引', 'source': '爱范儿', 'lang': '中', 'note': '终于不强迫把笔记锁进私有数据库，迁走毫无负担。'},
            ],
            'closing_note': '今天的重磅消息都在拼“把算力按进日常桌面的成本”，而好玩项目永远在证明“限制越狠、脑洞越疯”。以上内容取自中英文公开科技源与社区讨论，细节仍以一手发布为准。',
        }

        saved = store.save_report(self.base, '2026-12-04', v2, 'antigravity/gemini-4-neon-medium')
        self.assertGreaterEqual(saved['pdf_pages'], 2)
        self.assertLessEqual(saved['pdf_pages'], 3)
        tex_text = Path(saved['tex_path']).read_text(encoding='utf-8')
        self.assertIn('重磅要闻', tex_text)
        self.assertIn('趣味奇观', tex_text)
        self.assertIn('哈基米总评', tex_text)
        self.assertGreaterEqual(tex_text.count('哈基米锐评'), 7)

        read_back = store.read_report(self.base, '2026-12-04')
        self.assertIn('把踩坑失败样本也坦诚开源', read_back['text'])
        self.assertIn('功耗低到电池先老化', read_back['text'])

        with pymupdf.open(saved['pdf_path']) as doc:
            self.assertEqual(len(doc), saved['pdf_pages'])
            rect = doc[0].rect
            self.assertAlmostEqual(rect.width, 595.28, delta=3.0)
            self.assertAlmostEqual(rect.height, 841.89, delta=3.0)
            for page in doc:
                self.assertLessEqual(len(page.get_text().strip()), 1200)

        # Political content inside comment or fun_picks must be caught by filter
        bad = json.loads(json.dumps(v2))
        bad['fun_picks'][0]['comment'] = '这波纯粹是总统大选与国会制裁博弈。'
        bad['fun_picks'].pop(1)
        _, ok_bad = job._sanitize_or_check_report(bad)
        self.assertFalse(ok_bad)

    def test_collect_news_balances_bilingual_buckets_and_filters_wire_noise(self):
        now = 1_796_200_000.0
        fresh = now - 3600

        def fake_fetch(spec):
            name, _, category, lang, bucket = spec
            if name == 'IT之家':
                return [
                    {'source': 'IT之家', 'category': category, 'lang': 'zh', 'bucket': 'important', 'title': '某新款手机官图发布与外观配色预售价曝光', 'summary': '限时优惠到手价 2999 元。', 'url': 'https://it.example/noise1', 'published_at': '', '_ts': fresh, '_rank': 0},
                    {'source': 'IT之家', 'category': category, 'lang': 'zh', 'bucket': 'important', 'title': '某新势力旗舰座舱与线控底盘开启预售', 'summary': '补贴后起售价公布。', 'url': 'https://it.example/noise2', 'published_at': '', '_ts': fresh, '_rank': 0},
                    {'source': 'IT之家', 'category': category, 'lang': 'zh', 'bucket': 'important', 'title': '国产开源编译器优化 RISC-V 向量算子延迟', 'summary': '核心算子性能提升显著。', 'url': 'https://it.example/real1', 'published_at': '', '_ts': fresh, '_rank': 0},
                    {'source': 'IT之家', 'category': category, 'lang': 'zh', 'bucket': 'important', 'title': '新版开源内核驱动降低 NVMe 尾延迟', 'summary': '存储吞吐改善。', 'url': 'https://it.example/real2', 'published_at': '', '_ts': fresh, '_rank': 0},
                    {'source': 'IT之家', 'category': category, 'lang': 'zh', 'bucket': 'important', 'title': '第三条普通硬件补丁消息', 'summary': '用于测试上限截断。', 'url': 'https://it.example/real3', 'published_at': '', '_ts': fresh, '_rank': 0},
                ]
            if name == '量子位':
                return [{'source': name, 'category': category, 'lang': 'zh', 'bucket': 'important', 'title': '开源推理框架发布新特性', 'summary': '长上下文吞吐翻倍。', 'url': 'https://q.example/1', 'published_at': '', '_ts': fresh, '_rank': 0}]
            if name == 'Solidot 奇客':
                return [{'source': name, 'category': category, 'lang': 'zh', 'bucket': 'fun', 'title': '爱好者用电子墨水屏打造十年待机日历', 'summary': '低功耗极客实验。', 'url': 'https://s.example/1', 'published_at': '', '_ts': fresh, '_rank': 0}]
            if name == 'OpenAI News':
                return [{'source': name, 'category': category, 'lang': 'en', 'bucket': 'important', 'title': 'Measuring Agent Recovery in Sandboxes', 'summary': 'Reliability benchmark update.', 'url': 'https://oa.example/1', 'published_at': '', '_ts': fresh, '_rank': 0}]
            if name == 'arXiv cs.AI':
                return [{'source': name, 'category': category, 'lang': 'en', 'bucket': 'paper', 'title': 'Adaptive KV Cache Pruning for Long Reasoning', 'summary': 'Saves memory.', 'url': 'https://ax.example/1', 'published_at': '', '_ts': fresh, '_rank': 0}]
            return []

        fake_hn = [
            {'source': 'Hacker News', 'category': '极客社区', 'lang': 'en', 'bucket': 'fun', 'title': 'Running 700B Model on Weird Home Cluster', 'summary': 'Hacker News 热议（450 赞 / 120 评）', 'heat': 'HN 450赞/120评', 'url': 'https://hn.example/1', 'published_at': '', '_ts': fresh, '_rank': 450},
        ]

        with patch.object(job, '_fetch_one', side_effect=fake_fetch), patch.object(job, '_fetch_hn_top', return_value=fake_hn):
            picked = job.collect_news(max_items=20, now=now)

        titles = [item['title'] for item in picked]
        self.assertFalse(any('外观配色' in t or '线控底盘' in t for t in titles))
        ithome = [item for item in picked if item['source'] == 'IT之家']
        self.assertLessEqual(len(ithome), 2)
        langs = {item['lang'] for item in picked}
        self.assertEqual(langs, {'zh', 'en'})
        buckets = {item['bucket'] for item in picked}
        self.assertTrue({'important', 'fun', 'paper'} <= buckets)
        hn_picked = [item for item in picked if item['source'] == 'Hacker News']
        self.assertEqual(len(hn_picked), 1)
        self.assertEqual(hn_picked[0]['heat'], 'HN 450赞/120评')

    def test_complete_report_json_falls_back_from_antigravity_to_gateway(self):
        from types import SimpleNamespace
        (self.base / 'antigravity_tasks.json').write_text(json.dumps({'daily_report': 'gemini-4-neon-medium'}), encoding='utf-8')
        fake_route = SimpleNamespace(enabled=True, model='gemini-4-hydrogen')
        with (
            patch('hakimi.models.provider_health.availability', return_value={'mode': 'auto', 'user_paused': False}),
            patch('hakimi.models.antigravity_tasks.daily_report_text', side_effect=TimeoutError('slow')),
            patch('hakimi.models.vertex_route.load', return_value=fake_route),
            patch('hakimi.models.gateway_text.complete_via_gateway', return_value={'text': '{"ok":true}', 'model': 'gemini-4-hydrogen'}) as gw,
        ):
            raw, prov = job._complete_report_json(self.base, 'prompt')
        self.assertEqual(raw, '{"ok":true}')
        self.assertEqual(prov, 'gateway/gemini-4-hydrogen')
        self.assertEqual(gw.call_count, 1)
