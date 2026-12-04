"""Durable storage, retrieval and QQ delivery for Hakimi Daily Reports."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from urllib.parse import unquote
from zoneinfo import ZoneInfo

ZONE = ZoneInfo('America/New_York')
PDF_NAME_RE = re.compile(r'daily_report_\d{4}-\d{2}-\d{2}_[0-9a-f]{16}\.pdf')
IMAGE_NAME_RE = re.compile(r'_daily_report_\d{4}-\d{2}-\d{2}_[0-9a-f]{16}_p\d{2}\.jpg')


def project(base) -> Path:
    path = Path(base).resolve()
    return path.parent if path.name == 'official_test_runtime' else path


def folder(base) -> Path:
    return project(base) / 'state/daily_report'


def day_value(value=None) -> str:
    value = value or datetime.now(ZONE).date().isoformat()
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValueError('日期须使用 YYYY-MM-DD 格式')
    date.fromisoformat(value)
    return value


def load(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, path)


def entries(base) -> list[dict]:
    root = folder(base)
    if not root.exists():
        return []
    rows = []
    for path in sorted(root.glob('????-??-??/report.json')):
        row = load(path)
        if isinstance(row, dict) and isinstance(row.get('day'), str):
            rows.append(row)
    return rows


def latest_entry(base) -> dict | None:
    rows = entries(base)
    return rows[-1] if rows else None


def catalogue_summary(base, limit: int = 5) -> list[dict]:
    path = folder(base) / 'catalogue.jsonl'
    if not path.is_file():
        return []
    try:
        with path.open('rb') as stream:
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - 65536))
            raw = stream.read().decode('utf-8', 'replace')
    except OSError:
        return []
    rows = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get('day'):
            rows.append(item)
    return rows[-max(1, int(limit)):]


def _rebuild_catalogue(base):
    root = folder(base)
    rows = entries(base)
    catalogue = [
        {
            'day': r['day'],
            'issue': r.get('issue', 1),
            'title': r.get('title', ''),
            'subtitle': r.get('subtitle', ''),
            'pdf_pages': r.get('pdf_pages', 0),
            'preview': str(r.get('editors_note', '')).replace('\n', ' ')[:140],
        }
        for r in rows
    ]
    target = root / 'catalogue.jsonl'
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix('.tmp')
    tmp.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in catalogue), encoding='utf-8')
    os.replace(tmp, target)


def _lang_badge(value: object) -> str:
    text = str(value or '').strip()
    if not text:
        return ''
    short = {'中文': '中', '英文': '英', 'zh': '中', 'en': '英'}.get(text.lower(), text)
    return f'[{short}] '


def render_markdown(report: dict) -> str:
    day = report.get('day', '')
    issue = report.get('issue', 1)
    has_fun = bool(report.get('fun_picks'))
    lines = [
        f"# 哈基米日报 · 第 {issue} 期（{day}）",
        f"## {report.get('title', '')}",
        f"*{report.get('subtitle', '')}*",
        "",
        f"> {report.get('editors_note', '')}",
        "",
        "### 今日头版",
    ]
    lead = report.get('lead_story') or {}
    lines.extend([
        f"{_lang_badge(lead.get('lang'))}**[{lead.get('tag', '头版')}] {lead.get('headline', '')}**（来源：{lead.get('source', '')}）",
        "",
        str(lead.get('summary', '')),
        "",
        f"哈基米锐评：{lead.get('takeaway', '')}",
        "",
        "### 重磅要闻" if has_fun else "### AI 前沿",
    ])
    for item in report.get('ai_frontiers') or []:
        lines.append(
            f"- {_lang_badge(item.get('lang'))}**[{item.get('tag', 'AI')}] {item.get('headline', '')}**（{item.get('source', '')}）：{item.get('body', '')}"
        )
        if isinstance(item, dict) and str(item.get('comment') or '').strip():
            lines.append(f"  - 哈基米锐评：{str(item['comment']).strip()}")
    if has_fun:
        lines.extend(["", "### 趣味奇观"])
        secondary_items = report.get('fun_picks') or []
        default_tag = '趣闻'
    else:
        lines.extend(["", "### 科技雷达"])
        secondary_items = report.get('tech_radar') or []
        default_tag = '科技'
    for item in secondary_items:
        lines.append(
            f"- {_lang_badge(item.get('lang'))}**[{item.get('tag', default_tag)}] {item.get('headline', '')}**（{item.get('source', '')}）：{item.get('body', '')}"
        )
        if isinstance(item, dict) and str(item.get('comment') or '').strip():
            lines.append(f"  - 哈基米锐评：{str(item['comment']).strip()}")
    paper = report.get('paper_spotlight') or {}
    lines.extend([
        "",
        "### 论文趣读" if has_fun else "### 论文速读",
        f"**{paper.get('title', '')}**（{paper.get('source', '')}）",
        f"- 研究问题：{paper.get('problem', '')}",
        f"- 核心方法：{paper.get('method', '')}",
        f"- 关注价值：{paper.get('value', '')}",
    ])
    if isinstance(paper, dict) and str(paper.get('comment') or '').strip():
        lines.append(f"- 哈基米锐评：{str(paper['comment']).strip()}")
    lines.extend(["", "### 双语快讯" if has_fun else "### 极速资讯"])
    for item in report.get('quick_bytes') or []:
        if isinstance(item, dict):
            lines.append(f"- {_lang_badge(item.get('lang'))}**{item.get('headline', '')}**（{item.get('source', '')}）：{item.get('note', '')}")
        else:
            lines.append(f"- {item}")
    closing_label = "哈基米总评" if has_fun else "猫猫编者记"
    lines.extend(["", "---", f"{closing_label}：{report.get('closing_note', '')}", ""])
    return '\n'.join(lines)


def _validate_report(report: dict):
    if not isinstance(report, dict):
        raise ValueError('日报内容格式错误')
    for key in ('title', 'subtitle', 'editors_note', 'closing_note'):
        if not isinstance(report.get(key), str) or not report[key].strip():
            raise ValueError(f'日报缺少字段：{key}')
    lead = report.get('lead_story')
    if not isinstance(lead, dict) or not all(isinstance(lead.get(k), str) and lead[k].strip() for k in ('headline', 'source', 'summary', 'takeaway')):
        raise ValueError('日报缺少今日头版内容')
    ai_items = report.get('ai_frontiers')
    if not isinstance(ai_items, list) or not ai_items:
        raise ValueError('日报缺少栏目：ai_frontiers')
    has_secondary = False
    for sec in ('fun_picks', 'tech_radar'):
        if report.get(sec) is not None:
            items = report[sec]
            if not isinstance(items, list) or not items:
                raise ValueError(f'日报缺少栏目：{sec}')
            has_secondary = True
    if not has_secondary:
        raise ValueError('日报缺少栏目：fun_picks')
    for sec in ('ai_frontiers', 'fun_picks', 'tech_radar'):
        items = report.get(sec)
        if items is None:
            continue
        for item in items:
            if not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k].strip() for k in ('headline', 'source', 'body')):
                raise ValueError(f'日报条目不完整：{sec}')
    paper = report.get('paper_spotlight')
    if not isinstance(paper, dict) or not all(isinstance(paper.get(k), str) and paper[k].strip() for k in ('title', 'source', 'problem', 'method', 'value')):
        raise ValueError('日报缺少论文速读内容')
    quick = report.get('quick_bytes')
    if not isinstance(quick, list) or not quick:
        raise ValueError('日报缺少极速资讯')
    from hakimi.chat.interaction_policy import blocked_outgoing_topic
    if blocked_outgoing_topic(render_markdown(report)):
        raise ValueError('ignored_topic')


def next_issue_number(base, day: str) -> int:
    existing = load(folder(base) / day / 'report.json')
    if isinstance(existing, dict) and isinstance(existing.get('issue'), int):
        return existing['issue']
    rows = [r for r in entries(base) if r.get('day') < day]
    if not rows:
        return 1
    return max(int(r.get('issue') or 0) for r in rows) + 1


def save_report(base, day: str, report: dict, provider: str) -> dict:
    from hakimi.tools.daily_report_latex import compile_pdf
    import pymupdf

    day = day_value(day)
    _validate_report(report)
    day_dir = folder(base) / day
    day_dir.mkdir(parents=True, exist_ok=True)

    stored = dict(report)
    stored['day'] = day
    stored['issue'] = int(report.get('issue') or next_issue_number(base, day))
    stored['provider'] = provider
    stored['timezone'] = str(ZONE)
    stored['created_at'] = float(report.get('created_at') or time.time())

    latex_dir = day_dir / 'latex'
    pdf_built, _ = compile_pdf(stored, latex_dir)
    pdf_path = day_dir / f'hakimi_daily_{day}.pdf'
    shutil.copy2(pdf_built, pdf_path)

    qa_dir = day_dir / 'qa'
    qa_dir.mkdir(parents=True, exist_ok=True)
    for old_png in qa_dir.glob('page-*.png'):
        old_png.unlink(missing_ok=True)
    with pymupdf.open(pdf_path) as doc:
        if not len(doc) or any(p.rect.width <= 0 for p in doc):
            raise ValueError('日报 PDF 验收失败')
        for idx, page in enumerate(doc, 1):
            page.get_pixmap(matrix=pymupdf.Matrix(1.2, 1.2), alpha=False).save(qa_dir / f'page-{idx}.png')
        stored['pdf_pages'] = len(doc)

    stored['pdf_path'] = str(pdf_path)
    stored['tex_path'] = str(latex_dir / 'daily_report.tex')
    page_paths = render_page_images(base, stored)
    stored['page_images'] = [str(p) for p in page_paths]
    md_text = render_markdown(stored)
    md_tmp = (day_dir / 'report.md').with_suffix('.tmp')
    md_tmp.write_text(md_text, encoding='utf-8')
    os.replace(md_tmp, day_dir / 'report.md')
    stored['text'] = md_text
    write(day_dir / 'report.json', stored)
    _rebuild_catalogue(base)
    return stored


def read_report(base, day=None) -> dict:
    rows = entries(base)
    available = [r['day'] for r in rows[-7:]]
    if day is None or not str(day).strip():
        if not rows:
            raise ValueError('目前还没有生成过哈基米日报')
        row = rows[-1]
    else:
        target_day = day_value(str(day).strip())
        row = load(folder(base) / target_day / 'report.json')
        if not isinstance(row, dict):
            hint = '；已有期数：' + ', '.join(available) if available else ''
            raise ValueError(f'{target_day} 这一天还没有哈基米日报{hint}')
    return {
        'day': row['day'],
        'issue': row.get('issue', 1),
        'title': row.get('title', ''),
        'subtitle': row.get('subtitle', ''),
        'pdf_pages': row.get('pdf_pages', 0),
        'text': row.get('text') or render_markdown(row),
        'available_days': available,
    }


def _ensure_pdf(base, row: dict) -> Path:
    day = row['day']
    pdf_path = Path(row.get('pdf_path') or (folder(base) / day / f'hakimi_daily_{day}.pdf'))
    if pdf_path.is_file():
        return pdf_path
    from hakimi.tools.daily_report_latex import compile_pdf
    pdf_built, _ = compile_pdf(row, folder(base) / day / 'latex')
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pdf_built, pdf_path)
    return pdf_path


def render_page_images(base, row: dict, *, dpi: int = 130) -> list[Path]:
    """Render each A4 page of the daily report PDF into cached JPEG images."""
    from PIL import Image
    import pymupdf

    day = row['day']
    pdf_path = _ensure_pdf(base, row)
    pdf_mtime = pdf_path.stat().st_mtime
    pages_dir = folder(base) / day / 'pages'
    pages_dir.mkdir(parents=True, exist_ok=True)

    expected = int(row.get('pdf_pages') or 0)
    if expected > 0:
        cached = [pages_dir / f'page-{i:02d}.jpg' for i in range(1, expected + 1)]
        if all(p.is_file() and p.stat().st_mtime >= pdf_mtime for p in cached):
            return cached

    rendered: list[Path] = []
    with pymupdf.open(pdf_path) as doc:
        for idx, page in enumerate(doc, 1):
            dest = pages_dir / f'page-{idx:02d}.jpg'
            if dest.is_file() and dest.stat().st_mtime >= pdf_mtime:
                rendered.append(dest)
                continue
            pix = page.get_pixmap(dpi=dpi, alpha=False)
            tmp = pages_dir / f'.page-{idx:02d}.jpg.tmp'
            with Image.frombytes('RGB', (pix.width, pix.height), pix.samples) as img:
                img.save(tmp, format='JPEG', quality=82, optimize=True)
            os.replace(tmp, dest)
            rendered.append(dest)
    keep = {p.name for p in rendered}
    for stale in pages_dir.glob('page-*.jpg'):
        if stale.name not in keep:
            stale.unlink(missing_ok=True)
    return rendered


def submit_send(coordinator, token, provider, day, base, text=None) -> dict:
    from hakimi.chat.file_delivery import directory
    from hakimi.chat.reply_format import MAX_REPLY_SEGMENTS, text_bubbles

    if not coordinator.check_token(token, provider):
        return {'accepted': False, 'reason': 'stale_owner'}
    rows = entries(base)
    if day is None or not str(day).strip():
        if not rows:
            raise ValueError('目前还没有生成过哈基米日报')
        row = rows[-1]
    else:
        target_day = day_value(str(day).strip())
        row = load(folder(base) / target_day / 'report.json')
        if not isinstance(row, dict):
            avail = ', '.join(r['day'] for r in rows[-7:])
            raise ValueError(f'{target_day} 还没有哈基米日报' + (f'；已有：{avail}' if avail else ''))
    coordinator.record_progress(token)
    page_paths = render_page_images(base, row)[:MAX_REPLY_SEGMENTS]
    payload = coordinator.snapshot()['payload']
    out = directory(payload['session_key'], base)
    out.mkdir(parents=True, exist_ok=True)
    batch_id = uuid.uuid4().hex[:16]
    staged: list[tuple[str, Path]] = []
    for idx, src_img in enumerate(page_paths, 1):
        name = f"_daily_report_{row['day']}_{batch_id}_p{idx:02d}.jpg"
        dest = out / name
        shutil.copyfile(src_img, dest)
        staged.append((name, dest))

    segments = text_bubbles(text.strip())[:1] if isinstance(text, str) and text.strip() else []
    max_text = max(0, MAX_REPLY_SEGMENTS - len(staged))
    segments = segments[:max_text]

    coordinator.record_progress(token)
    result = coordinator.submit_reply(
        token,
        segments,
        provider,
        files=[{'name': name, 'mode': 'auto'} for name, _ in staged],
    )
    if not result.get('accepted'):
        for _, dest in staged:
            dest.unlink(missing_ok=True)
    else:
        result = dict(
            result,
            day=row['day'],
            title=row.get('title', ''),
            pdf_pages=row.get('pdf_pages', 0),
            image_count=len(staged),
        )
    return result


def render_fallback_images(base, session, pdf_name) -> Path:
    """Render an A4 daily report PDF into a stitched JPEG when file upload is rejected."""
    from PIL import Image
    import pymupdf
    from hakimi.chat.image_permissions import register_cached_image

    match = re.match(r'^daily_report_(\d{4}-\d{2}-\d{2})_[0-9a-f]{16}\.pdf$', str(pdf_name))
    if not match:
        raise ValueError('无效的日报文件名')
    day = match.group(1)
    row = load(folder(base) / day / 'report.json')
    if not isinstance(row, dict):
        raise ValueError('日报不存在')
    pdf_path = _ensure_pdf(base, row)
    digest = hashlib.sha256(pdf_path.read_bytes()).hexdigest()[:16]
    cache = Path(base) / 'state/img_cache'
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / f"img_{session.replace(':', '_')}_daily_report_{day}_{digest}.jpg"
    if not target.exists():
        pages = []
        with pymupdf.open(pdf_path) as doc:
            for page in doc:
                pix = page.get_pixmap(matrix=pymupdf.Matrix(1.6, 1.6), alpha=False)
                pages.append(Image.frombytes('RGB', (pix.width, pix.height), pix.samples))
        width = max(p.width for p in pages)
        height = sum(p.height for p in pages) + 16 * (len(pages) - 1)
        with Image.new('RGB', (width, height), (250, 248, 244)) as canvas:
            y = 0
            for page in pages:
                canvas.paste(page, ((width - page.width) // 2, y))
                y += page.height + 16
                page.close()
            canvas.save(target, 'JPEG', quality=90)
    register_cached_image(session, target, Path(base))
    return target


def cleanup(segments, base, reply_id, status):
    """Remove outgoing daily report PDFs after terminal delivery and record receipt."""
    from hakimi.chat.file_delivery import SEGMENT
    found = False
    for text in segments:
        match = SEGMENT.fullmatch(text)
        if not match:
            continue
        name = unquote(match[1])
        if not (IMAGE_NAME_RE.fullmatch(name) or PDF_NAME_RE.fullmatch(name)):
            continue
        for path in (Path(base) / 'state/outgoing_files').glob('*/' + name):
            if path.resolve() == path.absolute():
                path.unlink(missing_ok=True)
        found = True
    if found and reply_id:
        receipt = {'status': status, 'at': time.time()}
        if status != 'delivered':
            try:
                with (Path(base) / 'state/file_send_errors.jsonl').open('rb') as log:
                    log.seek(0, 2)
                    log.seek(max(0, log.tell() - 8192))
                    lines = log.read().decode('utf-8', 'replace').splitlines()
                for line in reversed(lines):
                    try:
                        error = json.loads(line)
                    except ValueError:
                        continue
                    if error.get('reply_id') == reply_id:
                        receipt.update(code=error.get('code', ''), reason=error.get('detail') or error.get('code', ''))
                        break
            except OSError:
                pass
        write(Path(base) / 'state/daily_report_receipts' / f'{reply_id}.json', receipt)


def wait_sent(base, reply_id, timeout=360):
    path = Path(base) / 'state/daily_report_receipts' / f'{reply_id}.json'
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = load(path)
        if row:
            if row.get('status') == 'delivered':
                return
            raise ValueError('日报未确认送达：' + (row.get('reason') or row.get('status', 'failed')))
        time.sleep(0.5)
    raise ValueError('日报发送结果待确认，请勿重复提交')
