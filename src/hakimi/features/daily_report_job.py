"""Scheduled 08:00 America/New_York tech & AI daily report generator (no politics)."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import fcntl
import html
import json
import os
from pathlib import Path
import re
import time
from urllib.error import URLError
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

from hakimi import paths
from hakimi.chat.interaction_policy import blocked_outgoing_topic
from hakimi.tools.daily_report_store import ZONE, folder, load, save_report, write

ROOT = paths.root()

# (source_name, url, category, lang, bucket)
FEEDS = (
    # English - Important AI & Tech
    ('OpenAI News', 'https://openai.com/news/rss.xml', 'AI官方', 'en', 'important'),
    ('Google AI Blog', 'https://blog.google/technology/ai/rss/', 'AI官方', 'en', 'important'),
    ('DeepMind Blog', 'https://deepmind.google/blog/rss.xml', 'AI研究', 'en', 'important'),
    ('Hugging Face Blog', 'https://huggingface.co/blog/feed.xml', '开源AI', 'en', 'important'),
    ('TechCrunch AI', 'https://techcrunch.com/category/artificial-intelligence/feed/', 'AI资讯', 'en', 'important'),
    ('The Verge AI', 'https://www.theverge.com/rss/ai-artificial-intelligence/index.xml', 'AI资讯', 'en', 'important'),
    ('MIT Tech Review', 'https://www.technologyreview.com/feed/', '深度科技', 'en', 'important'),
    # English - Fun, Geek & Science
    ('Lobsters', 'https://lobste.rs/rss', '极客社区', 'en', 'fun'),
    ('Simon Willison', 'https://simonwillison.net/atom/everything/', '开发随笔', 'en', 'fun'),
    ('Ars Technica', 'https://feeds.arstechnica.com/arstechnica/technology-lab', '硬核科技', 'en', 'fun'),
    ('Quanta Magazine', 'https://api.quantamagazine.org/feed/', '奇趣科学', 'en', 'fun'),
    # English - Papers
    ('arXiv cs.AI', 'https://export.arxiv.org/rss/cs.AI', '论文', 'en', 'paper'),
    ('arXiv cs.CL', 'https://export.arxiv.org/rss/cs.CL', '论文', 'en', 'paper'),
    # Chinese - Important AI & Tech
    ('量子位', 'https://www.qbitai.com/feed', '中文AI', 'zh', 'important'),
    ('爱范儿', 'https://www.ifanr.com/feed', '中文科技', 'zh', 'important'),
    ('IT之家', 'https://www.ithome.com/rss/', '科技快讯', 'zh', 'important'),
    # Chinese - Fun, Geek & Science
    ('Solidot 奇客', 'https://www.solidot.org/index.rss', '中文极客', 'zh', 'fun'),
    ('少数派', 'https://sspai.com/feed', '效率数码', 'zh', 'fun'),
    ('极客公园', 'https://www.geekpark.net/rss', '科技前沿', 'zh', 'fun'),
    ('阮一峰博客', 'https://www.ruanyifeng.com/blog/atom.xml', '科技周刊', 'zh', 'fun'),
)

_SLOW_FEEDS = frozenset({'DeepMind Blog', 'Quanta Magazine', '阮一峰博客'})
_WIRE_FEEDS = frozenset({'IT之家', '极客公园'})
_LOW_VALUE_WIRE = re.compile(
    r'参会指南|入场地图|购票|优惠券|到手价|预售价|起售价|官图发布|外观配色|'
    r'开启预售|补贴后|座舱|线控底盘|限时优惠|满减|开卖|发售日|海报曝光|设置界面.*微调'
)
_USER_AGENT = 'Mozilla/5.0 (compatible; HakimiDailyBot/1.0)'

_POLITICAL_ZH = re.compile(
    r'总统|总理|首相|国会|议会|参议院|众议院|大选|选举|竞选|政党|民主党|共和党|'
    r'白宫|克里姆林|国务院(?:发言人)?|外交[部官争]|制裁|关税|贸易战|地缘政治|'
    r'领土|主权|军队|战争|武装冲突|空袭|导弹|停火|抗议|游行|政变|弹劾|'
    r'部长|政府停摆|特朗普|川普|拜登|哈里斯|普京|泽连斯基|内塔尼亚胡|'
    r'政治|时政|党派|意识形态|立法争议|法案争议|意识形态审查|政治审查'
)
_POLITICAL_EN = re.compile(
    r'\b(?:trump|biden|harris|putin|zelensky|netanyahu|senate|congress|parliament|'
    r'election|campaign|democrat\w*|republican\w*|gop|white\s+house|tariff\w*|sanctions?|'
    r'geopolitic\w*|military|airstrike\w*|ceasefire|protest\w*|impeach\w*|politic\w*|'
    r'diploma\w*|missile\w*|warfare|regime|prime\s+minister|president|embassy|'
    r'national\s+security\s+council|export\s+control\s+ban)\b',
    re.I,
)


def is_political(text: object) -> bool:
    raw = str(text or '')
    if not raw.strip():
        return False
    return bool(_POLITICAL_ZH.search(raw) or _POLITICAL_EN.search(raw) or blocked_outgoing_topic(raw))


def _is_low_value_wire(source: str, title: str, summary: str) -> bool:
    return source in _WIRE_FEEDS and bool(_LOW_VALUE_WIRE.search(f'{title} {summary}'))


def _strip_html(raw: str) -> str:
    text = html.unescape(str(raw or ''))
    text = re.sub(r'<[^>]+>', ' ', text)
    return ' '.join(text.split())


def _parse_date(raw: str) -> datetime | None:
    text = str(raw or '').strip()
    if not text:
        return None
    try:
        dt = parsedate_to_datetime(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError, OverflowError):
        pass
    try:
        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _child_text(elem: ET.Element, names: tuple[str, ...]) -> str:
    for child in elem:
        local = child.tag.rsplit('}', 1)[-1]
        if local in names:
            if local == 'link' and not (child.text or '').strip():
                href = child.attrib.get('href', '').strip()
                if href:
                    return href
            text = ''.join(child.itertext()).strip()
            if text:
                return text
    return ''


def _parse_feed_xml(
    xml_bytes: bytes,
    source_name: str,
    category: str,
    lang: str = 'en',
    bucket: str = 'important',
) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    tag = root.tag.rsplit('}', 1)[-1].lower()
    nodes = [el for el in root.iter() if el.tag.rsplit('}', 1)[-1].lower() == ('entry' if tag == 'feed' else 'item')]
    items = []
    for node in nodes[:15]:
        title = _strip_html(_child_text(node, ('title',)))
        link = _child_text(node, ('link', 'id'))
        summary = _strip_html(_child_text(node, ('description', 'summary', 'content', 'encoded')))
        pub_raw = _child_text(node, ('pubDate', 'published', 'updated', 'date'))
        dt = _parse_date(pub_raw)
        if not title or is_political(title) or is_political(summary):
            continue
        items.append({
            'source': source_name,
            'category': category,
            'lang': lang,
            'bucket': bucket,
            'title': title[:180],
            'summary': summary[:420],
            'url': link[:300],
            'published_at': dt.isoformat() if dt else '',
            '_ts': dt.timestamp() if dt else 0.0,
            '_rank': 0,
        })
    return items


def _fetch_one(spec: tuple[str, str, str, str, str], timeout: float = 10.0) -> list[dict]:
    name, url, category, lang, bucket = spec
    req = Request(url, headers={'User-Agent': _USER_AGENT})
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read(1024 * 1024)
        return _parse_feed_xml(raw, name, category, lang=lang, bucket=bucket)
    except (OSError, URLError, ET.ParseError, ValueError):
        return []


def _fetch_hn_top(limit: int = 8, min_score: int = 80, timeout: float = 8.0) -> list[dict]:
    """Fetch top Hacker News stories ranked by community upvotes/comments."""
    try:
        req = Request('https://hacker-news.firebaseio.com/v0/topstories.json', headers={'User-Agent': _USER_AGENT})
        with urlopen(req, timeout=timeout) as resp:
            ids = json.loads(resp.read(256 * 1024))[:24]
    except (OSError, URLError, ValueError):
        return []

    def fetch_item(story_id):
        try:
            ireq = Request(
                f'https://hacker-news.firebaseio.com/v0/item/{int(story_id)}.json',
                headers={'User-Agent': _USER_AGENT},
            )
            with urlopen(ireq, timeout=min(timeout, 6.0)) as resp:
                return json.loads(resp.read(128 * 1024))
        except (OSError, URLError, ValueError, TypeError):
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        stories = list(pool.map(fetch_item, ids))

    cutoff = time.time() - 72 * 3600
    picked = []
    for story in stories:
        if not isinstance(story, dict) or story.get('type') != 'story' or story.get('deleted') or story.get('dead'):
            continue
        title = _strip_html(story.get('title') or '')
        raw_text = _strip_html(story.get('text') or '')
        score = int(story.get('score') or 0)
        comments = int(story.get('descendants') or 0)
        ts = float(story.get('time') or 0.0)
        if not title or score < min_score or (ts and ts < cutoff):
            continue
        if is_political(title) or is_political(raw_text):
            continue
        item_url = str(story.get('url') or f"https://news.ycombinator.com/item?id={story.get('id', '')}")
        picked.append({
            'source': 'Hacker News',
            'category': '极客社区',
            'lang': 'en',
            'bucket': 'fun',
            'title': title[:180],
            'summary': f'Hacker News 热议（{score} 赞 / {comments} 评）' + (f'：{raw_text[:260]}' if raw_text else ''),
            'heat': f'HN {score}赞/{comments}评',
            'url': item_url[:300],
            'published_at': datetime.fromtimestamp(ts, tz=timezone.utc).isoformat() if ts else '',
            '_ts': ts,
            '_rank': score,
        })
    picked.sort(key=lambda r: (r['_rank'], r['_ts']), reverse=True)
    return picked[:limit]


def collect_news(max_items: int = 42, now: float | None = None) -> list[dict]:
    """Fetch balanced Chinese & English tech/AI/geek sources, filter noise & politics, and deduplicate."""
    now_ts = time.time() if now is None else float(now)
    default_cutoff = now_ts - 72 * 3600
    slow_cutoff = now_ts - 168 * 3600

    with ThreadPoolExecutor(max_workers=8) as pool:
        hn_future = pool.submit(_fetch_hn_top)
        feed_batches = list(pool.map(_fetch_one, FEEDS))
        hn_items = hn_future.result()

    pools: dict[tuple[str, str], list[dict]] = {
        ('en', 'important'): [],
        ('zh', 'important'): [],
        ('en', 'fun'): [],
        ('zh', 'fun'): [],
        ('en', 'paper'): [],
    }

    for spec, batch in zip(FEEDS, feed_batches):
        source_name, _, _, lang, bucket = spec
        cap = 2 if source_name == 'IT之家' else 3
        kept = 0
        for item in batch:
            item_source = str(item.get('source') or source_name)
            cutoff = slow_cutoff if item_source in _SLOW_FEEDS else default_cutoff
            ts = float(item.get('_ts') or 0.0)
            if ts and ts < cutoff:
                continue
            title = str(item.get('title') or '')
            summary = str(item.get('summary') or '')
            if not title or is_political(title) or is_political(summary) or _is_low_value_wire(item_source, title, summary):
                continue
            enriched = dict(item)
            enriched.setdefault('source', item_source)
            enriched.setdefault('lang', lang)
            enriched.setdefault('bucket', bucket)
            enriched.setdefault('_rank', 0)
            key = (enriched['lang'], enriched['bucket'])
            pools.setdefault(key, []).append(enriched)
            kept += 1
            if kept >= cap:
                break

    hn_kept = 0
    for item in hn_items:
        ts = float(item.get('_ts') or 0.0)
        if ts and ts < default_cutoff:
            continue
        title = str(item.get('title') or '')
        summary = str(item.get('summary') or '')
        if not title or is_political(title) or is_political(summary):
            continue
        enriched = dict(item)
        enriched.setdefault('lang', 'en')
        enriched.setdefault('bucket', 'fun')
        enriched.setdefault('_rank', 0)
        pools.setdefault((enriched['lang'], enriched['bucket']), []).append(enriched)
        hn_kept += 1
        if hn_kept >= 8:
            break

    for rows in pools.values():
        rows.sort(key=lambda r: (r.get('_rank', 0), r.get('_ts', 0.0)), reverse=True)

    quotas = (
        (('en', 'important'), 10),
        (('zh', 'important'), 8),
        (('en', 'fun'), 11),
        (('zh', 'fun'), 8),
        (('en', 'paper'), 5),
    )

    seen_titles: set[str] = set()
    seen_urls: set[str] = set()
    selected: list[dict] = []
    cursors = {key: 0 for key in pools}
    counts = {key: 0 for key in pools}

    def _try_take(key: tuple[str, str]) -> bool:
        rows = pools.get(key, [])
        idx = cursors.get(key, 0)
        while idx < len(rows):
            item = rows[idx]
            idx += 1
            norm_title = re.sub(r'[\W_]+', '', str(item.get('title', '')).lower())
            url = str(item.get('url') or '')
            if not norm_title or norm_title in seen_titles or (url and url in seen_urls):
                continue
            seen_titles.add(norm_title)
            if url:
                seen_urls.add(url)
            cursors[key] = idx
            counts[key] = counts.get(key, 0) + 1
            selected.append({k: v for k, v in item.items() if k not in ('_ts', '_rank')})
            return True
        cursors[key] = idx
        return False

    # Round-robin across bilingual important/fun/paper buckets up to per-bucket quota
    # so both smaller max_items tests and full 42-item runs stay balanced.
    while len(selected) < max_items:
        progressed = False
        for key, cap in quotas:
            if len(selected) >= max_items:
                break
            if counts.get(key, 0) >= cap:
                continue
            if _try_take(key):
                progressed = True
        if not progressed:
            break

    # Backfill remaining capacity from any non-duplicate candidates
    if len(selected) < max_items:
        for key in list(pools):
            while len(selected) < max_items and _try_take(key):
                pass

    return selected


def parse_report(raw: str) -> dict:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError('invalid_daily_report')
    text = raw.strip()
    if text.startswith('```'):
        text = text.split('\n', 1)[1].rsplit('```', 1)[0].strip()
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError('invalid_daily_report_object')
    return data


def _sanitize_or_check_report(data: dict) -> tuple[dict, bool]:
    """Filter non-core political list items; return (cleaned_data, core_ok)."""
    core_texts = [
        data.get('title', ''),
        data.get('subtitle', ''),
        data.get('editors_note', ''),
        data.get('closing_note', ''),
        json.dumps(data.get('lead_story') or {}, ensure_ascii=False),
        json.dumps(data.get('paper_spotlight') or {}, ensure_ascii=False),
    ]
    if any(is_political(t) for t in core_texts):
        return data, False

    cleaned = dict(data)
    if 'fun_picks' in cleaned:
        radar_key = 'fun_picks'
    elif 'tech_radar' in cleaned:
        radar_key = 'tech_radar'
    else:
        return data, False

    for sec, min_keep in (('ai_frontiers', 2), (radar_key, 2), ('quick_bytes', 3)):
        rows = cleaned.get(sec)
        if not isinstance(rows, list):
            return data, False
        kept = [item for item in rows if not is_political(json.dumps(item, ensure_ascii=False))]
        if len(kept) < min_keep:
            return data, False
        cleaned[sec] = kept
    return cleaned, True


def _build_prompt(day: str, items: list[dict], *, extra_warning: str = '') -> str:
    schema_hint = {
        'title': '本期主标题（10-20字，凝练抓人，纯科技/AI向）',
        'subtitle': '副标题（14-26字，点明今日重磅进展与极客趣闻）',
        'editors_note': '编者按（60-90字，带猫猫轻巧吐槽与导读，点出今日看点）',
        'lead_story': {
            'tag': '今日头版',
            'lang': '英文 或 中文 或 中英',
            'headline': '头版大事件标题',
            'source': '媒体/机构名',
            'summary': '凝练总结正文（150-210字，分2个短自然段，讲透最硬核的变化，不堆砌琐碎参数）',
            'takeaway': '哈基米锐评（75-115字，直击本质、有态度，给出工程或行业判断，也可辛辣点破炒作点）',
        },
        'ai_frontiers': [
            {
                'tag': '模型/Agent/算力/开源（贴切短标签）',
                'lang': '中文 或 英文',
                'headline': '重磅新闻标题',
                'source': '来源',
                'body': '凝练总结（65-100字，只留干货结论与关键技术突破）',
                'comment': '哈基米锐评（35-55字，犀利判断工程痛点、真实门槛或路线博弈）',
            }
        ],
        'fun_picks': [
            {
                'tag': '极客玩具/奇趣科学/硬核折腾/开源奇物/反常识（贴切短标签）',
                'lang': '中文 或 英文',
                'headline': '趣味新闻标题（突出好玩、反直觉或鬼才折腾感）',
                'source': '来源（如 Hacker News / Solidot / Quanta / 少数派 等）',
                'body': '趣闻正文（65-100字，说清有趣在哪里、让人会心一笑或拍案的点）',
                'comment': '哈基米锐评（35-60字，机灵俏皮、允许适度吐槽或猫系脑洞延伸）',
            }
        ],
        'paper_spotlight': {
            'title': '精选论文标题（优先好玩、反常识或很实用的研究；中文译名+简明原题）',
            'source': 'arXiv 类别或来源',
            'problem': '研究解决什么问题（40-65字）',
            'method': '核心思路（50-75字）',
            'value': '实际启发或脑洞价值（40-65字）',
            'comment': '哈基米锐评（45-70字，用大白话点睛或犀利吐槽落地限制）',
        },
        'quick_bytes': [
            {
                'headline': '简讯标题（8-16字）',
                'source': '来源',
                'lang': '中 或 英',
                'note': '一句话看点 + 半句轻巧锐评（35-55字）',
            }
        ],
        'closing_note': '哈基米总评（85-125字，把今天中英文科技圈最值得玩味的主线或反差串成一段有态度的猫猫总评，末尾半句顺带轻点客观边界，少写套话）',
    }
    warning = f'\n特别注意：{extra_warning}\n' if extra_warning else ''
    return (
        f'你现在担任《哈基米日报》主编，请为美东日期 {day} 制作一期“好看、好笑、也有干货”的中英双语科技与AI早报。\n'
        '目标版面：大字号宽松单栏排版后落在 A4 纸 2 到 3 页（总中文字数严格控制在 1550 至 1950 字之间，切忌写超导致超过 3 页）。\n'
        '核心编辑原则：\n'
        '1. **双语兼顾**：下方素材同时含中文(`lang="zh"`)与英文(`lang="en"`)来源。正文各栏与双语快讯都必须均衡覆盖中英文优质消息（禁止只挑中文或只挑英文），英文内容全部消化成自然流畅的中文；\n'
        '2. **重要与有趣分栏**：\n'
        '   - `lead_story`（1 条）与 `ai_frontiers`（2 至 3 条）属于【重磅要闻】：只选今天真正有分量、改写工作流或技术风向的大事件；\n'
        '   - `fun_picks`（2 至 3 条）属于【趣味奇观】：专选 Hacker News 高赞折腾、奇怪好用的开源小工具、反常识科研实验、或者程序员/数码圈喜闻乐见的鬼才事件；\n'
        '   - `quick_bytes` 选 4 条（中英文各约 2 条，重要与有趣各半）；\n'
        '   - **主动过滤**无聊公关新闻（普通新机配色参数、车企常规座舱发布、参会购票指南、例行无感小补丁等一律别选）；\n'
        '3. **多写有料的“哈基米锐评”**：head、每条重磅、每条趣闻、论文速读和结尾总评都有哈基米锐评！要求观点鲜明、微毒舌但讲道理、偶尔带点猫系比喻或冷幽默，坚决杜绝“具有重要意义/值得期待/未来可期”这类空洞水话；\n'
        '4. **红线与边界**：严禁任何政治、时政、政党、选举、领导人、制裁、关税、地缘冲突或政府监管博弈内容，相关话题哪怕沾边也一律跳过；严格依据提供素材编写，不编造数据，不输出裸 Markdown 符号（**、#、```）。\n'
        f'{warning}'
        '请直接输出一个合法 JSON 对象，字段结构严格符合：\n'
        + json.dumps(schema_hint, ensure_ascii=False, indent=2)
        + '\n\n以下是今天采编到的中英文公开科技、极客与 AI 素材：\n'
        + json.dumps(items, ensure_ascii=False)
    )


def _complete_report_json(base: Path, prompt: str) -> tuple[str, str]:
    from hakimi.models import antigravity_tasks, aux_config, gateway_text, vertex_route
    from hakimi.models.provider_health import availability

    health = availability(base)
    options = antigravity_tasks.settings(base)
    model = options.get('daily_report') or options.get('diary')
    if model and health.get('mode') != 'dsh' and not health.get('user_paused'):
        try:
            return antigravity_tasks.daily_report_text(model, prompt, 180), 'antigravity/' + model
        except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
            print(json.dumps({
                'at': time.time(),
                'component': 'daily_report_primary',
                'provider': 'antigravity',
                'model': model,
                'error': type(exc).__name__,
            }), flush=True)

    route = vertex_route.load(base)
    if route.enabled:
        res = gateway_text.complete_via_gateway(
            base, prompt, tier='gemini-4-hydrogen', json_mode=True, max_tokens=6144, timeout=120, route=route
        )
        return res['text'], 'gateway/' + res.get('model', 'gemini-4-hydrogen')

    fb_cfg = aux_config.fallback_config(base)
    if fb_cfg.get('enabled') and fb_cfg.get('backend') == 'http_api':
        from hakimi.models.fallback_http import run_http_fallback
        result = run_http_fallback(prompt, base / 'official_test_runtime', timeout_seconds=120, cfg=fb_cfg)
        return result['text'], fb_cfg.get('model') or 'http_fallback'

    raise RuntimeError('daily_report_model_unavailable')


def generate(day: str, base=None) -> dict:
    root = Path(base) if base is not None else ROOT
    items = collect_news(max_items=42)
    if len(items) < 6:
        raise RuntimeError(f'insufficient_tech_news:{len(items)}')

    prompt = _build_prompt(day, items)
    raw, provider = _complete_report_json(root, prompt)
    parsed = parse_report(raw)
    cleaned, ok = _sanitize_or_check_report(parsed)
    if not ok:
        retry_prompt = _build_prompt(
            day,
            items,
            extra_warning='上一版草稿被检测到疑似涉政、关税、制裁或监管词汇，或栏目条数不足。请彻底删除任何政策/政经/地缘内容，替换为纯技术、极客趣闻或开源工程报道，并确保重磅要闻与趣味奇观各保留至少2条、双语快讯至少3条。',
        )
        raw, provider = _complete_report_json(root, retry_prompt)
        parsed = parse_report(raw)
        cleaned, ok = _sanitize_or_check_report(parsed)
        if not ok:
            raise ValueError('political_content_blocked')

    saved = save_report(root, day, cleaned, provider)
    (folder(root) / 'last_error.json').unlink(missing_ok=True)
    return {
        'status': 'generated',
        'day': saved['day'],
        'issue': saved['issue'],
        'title': saved['title'],
        'pdf_pages': saved['pdf_pages'],
        'provider': saved['provider'],
    }


def daily(now: datetime | None = None, *, force: bool = False, day: str | None = None, base=None) -> dict:
    root = Path(base) if base is not None else ROOT
    now_dt = now or datetime.now(ZONE)
    target_day = day or now_dt.date().isoformat()
    report_file = folder(root) / target_day / 'report.json'
    if not force and report_file.exists():
        return {'status': 'already_written', 'day': target_day}
    if not force:
        hm = now_dt.hour * 60 + now_dt.minute
        if not (7 * 60 + 50 <= hm < 12 * 60):
            return {'status': 'outside_window', 'day': target_day}
    root_dir = folder(root)
    root_dir.mkdir(parents=True, exist_ok=True)
    with (root_dir / 'write.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'writing', 'day': target_day}
        if not force and report_file.exists():
            return {'status': 'already_written', 'day': target_day}
        return generate(target_day, base=root)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Generate Hakimi daily tech & AI report')
    parser.add_argument('--force', action='store_true')
    parser.add_argument('--day', default=None)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        result = daily(force=args.force, day=args.day)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        write(folder(ROOT) / 'last_error.json', {'at': time.time(), 'type': type(exc).__name__, 'detail': str(exc)[:200]})
        raise SystemExit('Daily report generation failed: ' + type(exc).__name__ + ': ' + str(exc))


if __name__ == '__main__':
    raise SystemExit(main())
