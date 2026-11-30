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

FEEDS = (
    ('OpenAI News', 'https://openai.com/news/rss.xml', 'AI官方'),
    ('Google AI Blog', 'https://blog.google/technology/ai/rss/', 'AI官方'),
    ('Hugging Face Blog', 'https://huggingface.co/blog/feed.xml', '开源AI'),
    ('arXiv cs.AI', 'https://export.arxiv.org/rss/cs.AI', '论文'),
    ('arXiv cs.CL', 'https://export.arxiv.org/rss/cs.CL', '论文'),
    ('Hacker News', 'https://hnrss.org/frontpage?count=25', '极客社区'),
    ('Ars Technica', 'https://feeds.arstechnica.com/arstechnica/technology-lab', '硬核科技'),
    ('The Verge AI', 'https://www.theverge.com/rss/ai-artificial-intelligence/index.xml', 'AI资讯'),
    ('机器之心', 'https://www.jiqizhixin.com/rss', 'AI资讯'),
    ('量子位', 'https://www.qbitai.com/feed', 'AI资讯'),
    ('少数派', 'https://sspai.com/feed', '效率科技'),
    ('IT之家', 'https://www.ithome.com/rss/', '科技快讯'),
)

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


def _parse_feed_xml(xml_bytes: bytes, source_name: str, category: str) -> list[dict]:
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
            'title': title[:180],
            'summary': summary[:420],
            'url': link[:300],
            'published_at': dt.isoformat() if dt else '',
            '_ts': dt.timestamp() if dt else 0.0,
        })
    return items


def _fetch_one(spec: tuple[str, str, str], timeout: float = 10.0) -> list[dict]:
    name, url, category = spec
    req = Request(url, headers={'User-Agent': 'Mozilla/5.0 (compatible; HakimiDailyBot/1.0)'})
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read(1024 * 1024)
        return _parse_feed_xml(raw, name, category)
    except (OSError, URLError, ET.ParseError, ValueError):
        return []


def collect_news(max_items: int = 36, now: float | None = None) -> list[dict]:
    """Fetch public tech/AI feeds in parallel, drop political content, and deduplicate."""
    now_ts = time.time() if now is None else float(now)
    cutoff = now_ts - 72 * 3600
    all_items: list[dict] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        for batch in pool.map(_fetch_one, FEEDS):
            kept = 0
            for item in batch:
                if item['_ts'] and item['_ts'] < cutoff:
                    continue
                all_items.append(item)
                kept += 1
                if kept >= 4:
                    break
    all_items.sort(key=lambda r: r['_ts'], reverse=True)
    seen_titles: set[str] = set()
    seen_urls: set[str] = set()
    deduped = []
    for item in all_items:
        norm_title = re.sub(r'[\W_]+', '', item['title'].lower())
        url = item['url']
        if not norm_title or norm_title in seen_titles or (url and url in seen_urls):
            continue
        seen_titles.add(norm_title)
        if url:
            seen_urls.add(url)
        clean = {k: v for k, v in item.items() if k != '_ts'}
        deduped.append(clean)
        if len(deduped) >= max_items:
            break
    return deduped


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
    for sec, min_keep in (('ai_frontiers', 2), ('tech_radar', 2), ('quick_bytes', 3)):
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
        'subtitle': '副标题（14-26字，点明今日核心技术脉络）',
        'editors_note': '编者按（55-85字，2-3句精炼导读，带一点哈基米轻巧感）',
        'lead_story': {
            'tag': '今日头版',
            'headline': '头版大事件标题',
            'source': '媒体/机构名',
            'summary': '凝练总结正文（180-260字，分2个短自然段，提炼事件核心与关键技术影响，少堆砌琐碎参数）',
            'takeaway': '哈基米锐评（60-95字，一针见血点出工程或研究信号）',
        },
        'ai_frontiers': [
            {
                'tag': '模型/Agent/多模态/开源（任选贴切短标签）',
                'headline': '新闻标题',
                'source': '来源',
                'body': '高度凝练的总结（90-140字，先用自己的话消化提炼，直给结论与核心亮点）',
            }
        ],
        'tech_radar': [
            {
                'tag': '芯片/系统/开源/硬科技（任选贴切短标签）',
                'headline': '新闻标题',
                'source': '来源',
                'body': '简短扼要的总结（85-130字，保留关键看点、省去冗长背景铺垫）',
            }
        ],
        'paper_spotlight': {
            'title': '精选论文标题（准确中文译名+原名或简明原题）',
            'source': 'arXiv 类别或来源',
            'problem': '研究解决什么痛点（55-85字）',
            'method': '核心思路与方案（70-105字）',
            'value': '工程或研究价值（50-80字）',
        },
        'quick_bytes': [
            {
                'headline': '简讯标题（8-16字）',
                'source': '来源',
                'note': '真正的一句话看点（30-50字）',
            }
        ],
        'closing_note': '收尾寄语（45-75字，含客观边界说明）',
    }
    warning = f'\n特别注意：{extra_warning}\n' if extra_warning else ''
    return (
        f'你现在担任《哈基米日报》主编，请为美东日期 {day} 制作一期面向手机竖屏阅读的精炼科技与AI早报。\n'
        '目标版面：大字号宽松单栏排版后落在 A4 纸 2 到 3 页（总中文字数控制在 1400 至 1900 字之间，切忌写太长）。\n'
        '严格要求：\n'
        '1. 主题聚焦人工智能、大模型、开源项目、芯片硬件、软件工程与前沿科研；\n'
        '2. 严禁任何政治、时政、政党、选举、领导人、制裁、关税、地缘冲突或政府监管博弈内容，相关话题哪怕沾边也一律跳过；\n'
        '3. 面向手机竖屏阅读：先消化总结再落笔，少长难句、少复述琐碎数字或套餐档位，每条只保留最值得记住的结论与技术亮点，给版面留出呼吸感；\n'
        '4. 严格依据下方提供的真实科技资讯素材编写，不得编造未给出的数字、论文结论或公司发布；不输出裸 Markdown 符号（**、#、```）；\n'
        '5. ai_frontiers 选 3 条，tech_radar 选 2 至 3 条，quick_bytes 选 4 至 5 条（尽量覆盖不同来源与子领域）。\n'
        f'{warning}'
        '请直接输出一个合法 JSON 对象，字段结构严格符合：\n'
        + json.dumps(schema_hint, ensure_ascii=False, indent=2)
        + '\n\n以下是今天采编到的公开科技与 AI 素材：\n'
        + json.dumps(items, ensure_ascii=False)
    )


def _complete_report_json(base: Path, prompt: str) -> tuple[str, str]:
    from hakimi.models import antigravity_tasks, aux_config, gateway_text, vertex_route
    from hakimi.models.provider_health import availability

    health = availability(base)
    options = antigravity_tasks.settings(base)
    model = options.get('daily_report') or options.get('diary')
    if model and health.get('mode') != 'dsh' and not health.get('user_paused'):
        return antigravity_tasks.daily_report_text(model, prompt, 180), 'antigravity/' + model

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
    items = collect_news(max_items=36)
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
            extra_warning='上一版草稿被检测到疑似涉政、关税、制裁或监管词汇。请彻底删除任何政策/政经/地缘内容，全部替换为纯技术、科研或开源工程报道。',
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
