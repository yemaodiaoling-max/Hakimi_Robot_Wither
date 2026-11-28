"""Bilibili mini-app cards that QQ delivers without a link are found by exact title."""
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from hakimi.tools import bilibili_video as video

TITLE = '小鹿第一次试玩新地图，结果在出生点迷路了半小时【小鹿日常12】'


def card(title=TITLE, source='哔哩哔哩'):
    # The exact shape the official QQ lane stores (CQ-escaped brackets, no jump URL).
    return ('&#91;卡片消息&#93; 小程序\n摘要: &#91;QQ小程序&#93;' + title +
            '\nsource_logo: https://open.gtimg.cn/open/app_icon/x_100_m.png\ntitle: ' + title +
            '\npreview: https://qq.ugcimg.cn/v1/abc/def\nsource: ' + source + '\n')


class FakeOpener:
    def __init__(self, results, code=0):
        self.results, self.code, self.urls = results, code, []

    def open(self, request, timeout=None):
        self.urls.append(request.full_url)
        if 'finger/spi' in request.full_url:
            body = {'code': 0, 'data': {'b_3': 'synthetic-buvid3', 'b_4': 'synthetic-buvid4'}}
        else:
            body = {'code': self.code, 'data': {'result': self.results}}
        return io.BytesIO(json.dumps(body, ensure_ascii=False).encode())


def search_results(*pairs):
    return [{'bvid': bvid, 'title': title} for bvid, title in pairs]


class MiniappTitleTests(unittest.TestCase):
    def test_title_is_read_from_the_official_card_text(self):
        self.assertEqual(video.miniapp_title(card()), TITLE)
        self.assertIsNone(video.find_url(card()))

    def test_generic_or_foreign_or_plain_text_is_ignored(self):
        self.assertIsNone(video.miniapp_title(card('嗶哩嗶哩')))
        self.assertIsNone(video.miniapp_title(card(source='腾讯视频')))
        self.assertIsNone(video.miniapp_title('title: ' + TITLE + '\nsource: 哔哩哔哩'))

    def test_quoted_card_still_counts(self):
        quoted = '[引用 小鹿 的消息(id=5): "' + card() + '"] 这个好笑'
        self.assertEqual(video.miniapp_title(quoted), TITLE)

    def test_search_takes_only_an_exact_title_match(self):
        opener = FakeOpener(search_results(
            ('BV1aaaaaaaaa', '小鹿第一次试玩新地图（二创）'),
            ('BV1bbbbbbbbb', '<em class="keyword">小鹿第一次试玩新地图</em>，结果在出生点迷路了半小时【小鹿日常12】')))
        with patch('urllib.request.build_opener', return_value=opener):
            self.assertEqual(video.search_title(TITLE), 'https://www.bilibili.com/video/BV1bbbbbbbbb')
        self.assertIn('finger/spi', opener.urls[0])
        self.assertIn('search_type=video', opener.urls[1])

    def test_no_exact_match_or_bad_answer_is_none(self):
        for opener in (FakeOpener(search_results(('BV1aaaaaaaaa', '别的视频'))), FakeOpener([], code=-412)):
            with patch('urllib.request.build_opener', return_value=opener):
                self.assertIsNone(video.search_title(TITLE))

    def test_network_failure_is_a_video_error(self):
        class Broken:
            def open(self, request, timeout=None):
                raise OSError('offline')
        with patch('urllib.request.build_opener', return_value=Broken()):
            with self.assertRaisesRegex(video.VideoError, 'QQ_MINIAPP_SEARCH_UNAVAILABLE'):
                video.search_title(TITLE)

    def test_card_source_appends_the_found_link_and_respects_message_id(self):
        rows = [{'message_id': '1', 'user_id': 'u1', 'text': card()},
                {'message_id': '2', 'user_id': 'SELF', 'text': card()},
                {'message_id': '3', 'user_id': 'u2', 'text': '哈基米看看'}]
        with patch.object(video, 'search_title', return_value='https://www.bilibili.com/video/BV1bbbbbbbbb') as search:
            row, problem = video.card_source(rows)
            self.assertIsNone(problem)
            self.assertEqual(row['message_id'], '1')
            self.assertEqual(video.find_url(row['text']), 'https://www.bilibili.com/video/BV1bbbbbbbbb')
            self.assertEqual(rows[0]['text'], card())  # input rows untouched
            self.assertEqual(video.card_source(rows, '3'), (None, None))
            search.assert_called_once_with(TITLE, timeout=6)
        with patch.object(video, 'search_title', return_value=None):
            self.assertEqual(video.card_source(rows), (None, 'QQ_MINIAPP_TITLE_NOT_FOUND'))


class EntryPointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.payload = {'session_key': 'group:123', 'recent_context_messages': [
            {'session_key': 'group:123', 'message_id': '7', 'user_id': 'u1', 'text': card()},
            {'session_key': 'group:123', 'message_id': '8', 'user_id': 'u2', 'text': '@哈基米 这个视频讲了啥'}]}

    def test_vertex_watch_miniapp_uses_the_title_lookup(self):
        from hakimi.models.vertex_session import VertexSession
        seen = {}
        def prepare(payload, base, *, timeout_seconds, source, owner):
            seen['url'] = video.find_url(source['text'])
            return {'status': 'observed', 'summaries': ['看到了']}
        with patch('hakimi.web.search_policy.network_allowed', return_value=True), \
                patch.object(video, 'search_title', return_value='https://www.bilibili.com/video/BV1bbbbbbbbb'), \
                patch.object(video, 'prepare', side_effect=prepare), \
                patch.object(video, 'selected_frames', return_value=[]), \
                patch.object(video, 'brief', side_effect=lambda report: report):
            result = VertexSession._tool(SimpleNamespace(cwd=self.base), 'video.watch_miniapp', {},
                                         {'payload': self.payload, 'token': 't'}, 55)
        self.assertTrue(result['ok'])
        self.assertEqual(seen['url'], 'https://www.bilibili.com/video/BV1bbbbbbbbb')

    def test_vertex_reports_a_title_that_bilibili_does_not_have(self):
        from hakimi.models.vertex_session import VertexSession
        with patch('hakimi.web.search_policy.network_allowed', return_value=True), \
                patch.object(video, 'search_title', return_value=None):
            result = VertexSession._tool(SimpleNamespace(cwd=self.base), 'video.watch_miniapp', {},
                                         {'payload': self.payload, 'token': 't'}, 55)
        self.assertEqual(result['error'], 'QQ_MINIAPP_TITLE_NOT_FOUND')

    def test_linkless_card_offers_the_video_tools(self):
        from hakimi.prompt.tool_selection import VIDEO, select_names
        from hakimi.prompt.tool_catalog import BY_NAME
        names = select_names(self.payload, set(BY_NAME), self.base)
        self.assertTrue(VIDEO <= names)


if __name__ == '__main__':
    unittest.main()
