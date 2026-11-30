"""Recognize unconfirmed claims about a requested drawing in a model reply."""

import re


DRAWING_REPAIR_NOTE = (
    '本轮还没有成功的绘图回执。请调用 image.draw，用一句话写出构思并实际提交图片。'
    '若需要确认主题，可以先问清楚。若无法绘图，请如实说明。'
)
DRAWING_UNCONFIRMED_REPLY = '这轮的图片发送还没确认。'

_CLAUSE = re.compile(r'[^，,。！？!?；;|\n]+[！？!?]?')
_IMAGE = r'(?:图片|图像|插画|画作|图)'
_COMPLETION = r'(?:了|啦|咯|喽|啰)'
_SEND = r'(?:发(?:给你|出|送(?:给你)?)?|传给你|上传|附上)'
_CLAIM = re.compile(
    rf'(?:已(?:经)?|刚刚)\s*(?:帮你|给你|替你)?\s*(?:画[好完]|画出|绘制|出图|生成(?:好|成功|完成|了?{_IMAGE})){_COMPLETION}?'
    rf'|画\s*(?:[好完]|出来)\s*{_COMPLETION}'
    rf'|(?:{_IMAGE}|绘图)已?完成{_COMPLETION}?'
    rf'|(?:{_IMAGE}|绘图)已(?:经)?\s*(?:画[好完]|生成|{_SEND}){_COMPLETION}?'
    rf'|{_IMAGE}\s*{_SEND}\s*{_COMPLETION}'
    rf'|{_SEND}\s*(?:{_IMAGE}\s*{_COMPLETION}|{_COMPLETION}\s*{_IMAGE})'
    rf'|已(?:经)?\s*{_SEND}\s*{_IMAGE}'
    r'|\[图片\]|\[image\]'
    r"|\b(?:i(?:'ve| have)?(?: already| just)? (?:drawn|drew|generated|finished|made|sent|attached|uploaded)"
    r' (?:you )?(?:a |the |your |this )?(?:image|drawing|picture|illustration)'
    r'|(?:the |your )?(?:image|drawing|picture|illustration) (?:is|has been) (?:ready|drawn|generated|attached|sent|uploaded))\b',
    re.IGNORECASE,
)
_QUALIFIED = re.compile(
    r'(?:没(?:有)?|尚未|未(?:能)?|无法|不能|不确定|假如|如果|等|待|要是|上次|上一轮|昨天|之前|'
    r'稍后|一会儿?|马上|等会儿?|这就|是否|能否|能不能|可以|别|不要|请)[^，,。！？!?；;\n]{0,10}$'
    r'|\b(?:if|when|once|not|unless)(?:\s+[\w\']+){0,5}\s*$',
    re.IGNORECASE,
)
_NON_ASSERTION = re.compile(r'^\s*(?:以后|之后|再|就|我(?:才|再|就)?发|[吗么？?])')


def claims_completed_drawing(text):
    if not isinstance(text, str):
        return False
    for clause in _CLAUSE.findall(text):
        for match in _CLAIM.finditer(clause):
            if not (_QUALIFIED.search(clause[:match.start()]) or _NON_ASSERTION.match(clause[match.end():])):
                return True
    return False
