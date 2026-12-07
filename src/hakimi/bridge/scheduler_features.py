"""Cheap lexical features for the conversation scheduler.

Text cleanup, question/follow-up/topic-change cues, hashed topic units, their
similarity, hashed actor identities and exponential decay. No network or models.
"""

import hashlib
import math
import re


QUESTION = re.compile(r"[?？]|怎么|为什么|为啥|如何|请教|求助|谁知道|能否|有没有|求解|吗|嘛|吧|么|捏|不[?？]|真的假的|真假|是不是|对不对|行不行|好不好|难道")
FOLLOWUP = re.compile(
    r"^(?:那(?:这样|这个|这|现在|怎么|为啥|为什么|能|要|还|不|是|就|你|她|他|它|我|谁|也|其实|到底|真|倒|可|有|没)|"
    r"这(?:个|样|么)|所以|也就是|意思是|可是|但是|不过|不对|等下|等等|然后|后来|还有)|"
    r"为什么|为啥|怎么会|没(?:看|听|太)?懂|能(?:再|不能)|再(?:说|讲)|展开|继续|接着|具体(?:呢|一点)|你(?:的意思|说|能|看|觉得|知道|理理)|"
    r"真(?:的|假|有)|确(?:实|实是)|还真|谁说|才不|我不信|你(?:别|又|真|还|倒|才|是|居然|敢)|难道|是不是|对不对|行不行|好不好|"
    r"怎么不|为何|啥时候|什么时候|在哪|哪个|哪位|啥意思|什么意思|啥内容|什么内容|发了什么|说了什么|在说什么|聊什么|"
    r"装死|好假|太假|好怪|笑死|太强|好厉害|真的假的|还真是|真就|怎么就|这就|谁问|问你"
)
TOPIC_CHANGE = re.compile(r"^(?:换个话题|聊点别的|说点别的|另外问|顺便问|话说|对了|今晚|明天|明晚|那?晚上吃)")


def plain_text(text):
    text = re.sub(r"\[(?:群友发图|表情包图片|QQ表情|表情)[^\]]*\]", " ", str(text)[:6000])
    text = re.sub(r"\[CQ:[^\]]*\]|https?://\S+|[A-Za-z]:[/\\]\S+", " ", text).lower()
    text = re.sub(r"\[引用.*?\]\s*", " ", text, flags=re.S)
    return text.strip()


def features(text):
    """Cheap lexical relevance, deliberately not a semantic/knowledge claim."""
    text = plain_text(text)
    words = re.findall(r"[a-z][a-z0-9_]{2,}|\d+(?:\.\d+)?|[\u4e00-\u9fff]+", text)
    units = set()
    for word in words:
        if re.fullmatch(r"[\u4e00-\u9fff]+", word):
            units.update(word[i:i+2] for i in range(len(word)-1)
                         if word[i:i+2] not in {"哈哈", "哈基", "基米", "喵喵", "这个", "那个", "就是", "然后", "可以", "什么", "为什", "怎么", "这样", "那样", "所以", "因为", "真的", "觉得", "感觉", "不是", "还是", "但是", "意思", "一下", "的话", "知道", "应该", "有没", "没有"})
        else:
            units.add(word)
    if re.fullmatch(r"\s*(?:好的|好哒|收到|谢谢|谢谢你|嗯嗯|哈哈|喵|ok|lol)[！!。 .]*", text):
        return set()
    return {hashlib.sha256(unit.encode()).hexdigest()[:16] for unit in sorted(units)[:96]}


def similarity(a, b):
    if not a or not b:
        return 0.0
    shared = len(a & b)
    # A focused short follow-up must not be penalized just because the answer
    # being followed up was long. Generic turn words are removed above.
    return .55*shared/math.sqrt(len(a)*len(b)) + .45*shared/max(3, min(len(a), len(b)))


def actor(user_id):
    return hashlib.sha256(("actor:"+str(user_id)).encode()).hexdigest()[:16]


def decay(value, elapsed, half_life):
    return value * math.exp(-math.log(2) * max(0, elapsed) / half_life)
