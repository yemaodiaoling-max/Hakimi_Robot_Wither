"""A bare BV id is found even when the chat text opens with a quote or an @ mention."""
import json
import unittest

from hakimi.tools.bilibili_video import find_url

VIDEO = 'https://www.bilibili.com/video/BV1wJ1SzkE6B'


class BareBvAfterQuoteTests(unittest.TestCase):
    def test_quoted_reply_with_bare_bv(self):
        self.assertEqual(find_url('[引用消息(id=8521277349548686374)] @哈基米 BV1wJ1SzkE6B选项看这个吧'), VIDEO)

    def test_at_mention_code_before_bare_bv(self):
        self.assertEqual(find_url('[CQ:at,qq=1] BV1wJ1SzkE6B'), VIDEO)

    def test_plain_text_and_labelled_links_still_work(self):
        self.assertEqual(find_url('@哈基米 BV1wJ1SzkE6B'), VIDEO)
        self.assertEqual(find_url('[B站视频：' + VIDEO + ']'), VIDEO)
        self.assertEqual(find_url('[引用消息(id=1)] https://b23.tv/abcd123'), 'https://b23.tv/abcd123')

    def test_card_payload_still_ignores_bv_in_titles(self):
        card = json.dumps({'meta': {'detail_1': {'title': 'BV1wJ1SzkE6B 合集', 'preview': 'x'}}}, ensure_ascii=False)
        self.assertIsNone(find_url(card))
        linked = json.dumps({'meta': {'detail_1': {'qqdocurl': VIDEO + '?share=1'}}})
        self.assertEqual(find_url(linked), VIDEO)


if __name__ == '__main__':
    unittest.main()
