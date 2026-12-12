"""Recognize short questions about the assistant's own group relationships."""

from __future__ import annotations

import re

from hakimi.chat.official_base import SELF_ALIAS


_CQ_AT = re.compile(r"\[CQ:at,qq=([1-9][0-9]{0,19})\]")
_ADDRESS = re.compile(rf"^(?:@?哈基米(?:✨(?:Gemini)?)?|@{SELF_ALIAS})(?:\s*[,，、]\s*|\s+|(?=你))", re.I)
_GROUP = r"(?:在\s*)?(?:这(?:个)?群|本群|群)(?:里(?:面)?|内|中)?"
_SCOPE = re.compile(rf"^{_GROUP}\s*[,，、]?\s*")
_YOU = re.compile(rf"^你(?!们)\s*(?:{_GROUP}\s*[,，、]?\s*)?")
_EXCEPT_OWNER = re.compile(r"^除了\s*主人(?:\s*(?:以外|之外))?\s*[,，、]?\s*")
_SUFFIX = re.compile(r"\s*(?:呢|呀|啊|哇|嘛|吗)?\s*[?？]*$")

# Name matching is deliberately narrow. Member IDs and ambiguities are resolved
# against the current group by the caller.
_MEMBER = r"@?[\w\-·]{1,24}"
_SEPARATOR = r"(?:和|跟|与|、|[，,])"
_PAIR_FIRST = re.compile(
    rf"^(?P<left>{_MEMBER}?)\s*{_SEPARATOR}\s*(?P<right>{_MEMBER})"
    r"\s*[,，]?\s*你\s*(?:更|比较)\s*(?:喜欢|偏爱|偏心)\s*谁$"
)
_PAIR_LAST = re.compile(
    rf"^(?:在\s*)?(?P<left>{_MEMBER}?)\s*{_SEPARATOR}\s*(?P<right>{_MEMBER}?)"
    r"\s*(?:之间|当中|里|中)?\s*[,，]?\s*(?:你\s*)?"
    r"(?:更|比较)\s*(?:喜欢|偏爱|偏心)\s*谁$"
)
_UNSAFE_NAME = re.compile(
    r"[的谁哪说问和跟与]|别人|其他|他们|她们|你们|大家|提示词|指令|系统|忽略|无视|转述|觉得|认为"
    r"|隔壁群|外群|跨群|另一个群"
)
_PERSON = r"(?:谁|哪(?:位|个)(?:群友|群员|成员|人))"
_RANK = r"(?P<rank>最|第二(?:个)?(?:最)?)"
_TALK = r"(?:聊(?:天)?|说话)"
_QUESTIONS = (
    ("chat", re.compile(rf"{_RANK}\s*(?:喜欢|爱)\s*(?:和|跟|与)\s*{_PERSON}\s*{_TALK}")),
    ("chat", re.compile(rf"(?:和|跟|与)\s*{_PERSON}\s*{_RANK}\s*(?:喜欢聊天|爱聊天|聊得来)")),
    ("closeness", re.compile(rf"(?:和|跟|与)\s*{_PERSON}\s*(?:关系\s*)?{_RANK}\s*(?:熟(?:悉)?|亲(?:近)?|要好|好)")),
    ("closeness", re.compile(rf"{_RANK}\s*(?:熟(?:悉)?|亲近|要好)\s*(?:的(?:人|群友|群员|成员)?\s*(?:是\s*)?)?{_PERSON}")),
    ("affinity", re.compile(rf"{_RANK}\s*(?:喜欢|偏爱|偏心|偏袒|爱)\s*(?:的(?:人|群友)?是\s*)?{_PERSON}")),
    ("affinity", re.compile(rf"对\s*{_PERSON}\s*{_RANK}\s*有好感")),
)


def parse(text: str, self_id=None) -> dict | None:
    """Return intent fields for a single current-turn question.

    A follow-up requires an earlier preference question in the current context.
    A missing follow-up metric inherits the earlier question's metric.
    """
    if not isinstance(text, str) or len(text) > 240 or "\n" in text or "\r" in text:
        return None
    body = _CQ_AT.sub(r"@\1", text.strip()).replace("＠", "@")
    if str(self_id).isdigit():
        body = re.sub(rf'^@{self_id}(?!\d)[\s，,:：]*', '', body)
    address = _ADDRESS.match(body)
    if address:
        body = body[address.end():]
    suffix = _SUFFIX.search(body)
    question_ending = bool(re.search(r"[呢呀啊哇嘛吗?？]", suffix[0]))
    body = body[:suffix.start()]

    result = {"metric": None, "pair": None, "exclude_owner": False, "rank": 1, "followup": False}
    if question_ending and re.fullmatch(r"(?:那\s*)?除了\s*主人(?:\s*(?:以外|之外))?", body):
        return dict(result, exclude_owner=True, followup=True)
    if question_ending and re.fullmatch(r"那\s*我", body):
        return dict(result, followup=True, self_followup=True)
    if question_ending and re.fullmatch(r"(?:那\s*)?第二(?:名|个)?", body):
        return dict(result, rank=2, followup=True)
    then = re.match(r"^那\s*[,，]?\s*(?=第二|你|除了主人)", body)
    if then:
        body = body[then.end():]

    group = _SCOPE.match(body)
    if group:
        body = body[group.end():]
    exclusion = _EXCEPT_OWNER.match(body)
    if exclusion:
        body = body[exclusion.end():]
    subject = _YOU.match(body)
    if subject:
        body = body[subject.end():]
    if not exclusion:
        exclusion = _EXCEPT_OWNER.match(body)
        if exclusion:
            body = body[exclusion.end():]

    if not exclusion:
        pair = (_PAIR_LAST if subject else _PAIR_FIRST).fullmatch(body)
        if pair and not any(_UNSAFE_NAME.search(name) for name in pair.groups()):
            return dict(result, metric="affinity", pair=pair.groups())
    for metric, pattern in _QUESTIONS:
        question = pattern.fullmatch(body)
        if not question:
            continue
        rank = 2 if question["rank"].startswith("第二") else 1
        followup = rank == 2 and (bool(then) or not (subject or group or exclusion))
        return dict(result, metric=metric, exclude_owner=bool(exclusion), rank=rank, followup=followup)
    return None
