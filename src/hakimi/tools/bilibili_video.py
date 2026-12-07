"""QQ-visible link parsing and program delegation to the video companion."""
from hakimi import paths
from contextlib import closing
import hashlib
import html
import math
import os
import signal
import sqlite3
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, unquote

from hakimi.core.context_window import select_context
from hakimi.core.runtime_io import read_json_cached

ROOT = paths.base()
LINK = re.compile(r"(?<![A-Za-z0-9_.-])(?:https?://)?(?:(?:www\.|m\.)?bilibili\.com/video/(?:BV[A-Za-z0-9]{10}|av\d+)(?:\?[^\s\"<>\[\]]*)?|b23\.tv/[A-Za-z0-9]+)", re.I)
QQ_SHARE = re.compile(r"(?<![A-Za-z0-9_.-])(?:https?://)?m\.q\.qq\.com/a/s/[A-Za-z0-9]+", re.I)
BARE_BV = re.compile(r"(?<![A-Za-z0-9_])BV[A-Za-z0-9]{10}(?![A-Za-z0-9_])")


def _decode(text):
    for _ in range(3):
        decoded = unquote(html.unescape(text)).replace("\\/", "/")
        if decoded == text:break
        text = decoded
    return text


def _card_values(value):
    """Read actual link fields, never a thumbnail or title containing a BV ID."""
    root = ROOT.parent if ROOT.name == "official_test_runtime" else ROOT
    settings = read_json_cached(root/"video_tools_config.json", {})
    rules = settings.get("qq_miniapp", {})
    url_fields = {"qqdocurl", "qqdoc_url", "jumpurl", "jump_url", "url", "targeturl", "target_url", "href", "link", "path", "weburl"}
    payload_fields = {"data", "json", "payload", "content", "ark_data", "bytesdata", "bytes_data"}
    for fields, name in ((url_fields, "extra_url_fields"), (payload_fields, "extra_payload_fields")):
        fields.update(key.lower() for key in rules.get(name, []) if isinstance(key, str))
    budget = 256
    def walk(item, depth=0, text_ok=False):
        nonlocal budget
        budget -= 1
        if budget < 0 or depth > 8:return
        if isinstance(item, str):
            text = _decode(item[:32000])
            try:
                decoded, _ = json.JSONDecoder().raw_decode(text.lstrip())
            except ValueError:
                if text_ok:yield text
            else:
                yield from walk(decoded, depth+1, text_ok)
        elif isinstance(item, dict):
            if str(item.get("key", "")).strip("#").lower() in url_fields:
                yield from walk(item.get("value"), depth+1, True)
            for key, child in list(item.items())[:64]:
                key = str(key).lower()
                if key in {"bvid", "bv_id"} and re.fullmatch(r"BV[A-Za-z0-9]{10}", str(child)):
                    yield "https://www.bilibili.com/video/"+str(child)
                elif key == "path" and isinstance(child, str):
                    bvid = parse_qs(urlsplit(_decode(child)).query).get("bvid", [""])[0]
                    if re.fullmatch(r"BV[A-Za-z0-9]{10}", bvid):yield "https://www.bilibili.com/video/"+bvid
                    yield from walk(child, depth+1, True)
                elif isinstance(child, (dict, list)) or key in url_fields | payload_fields:
                    yield from walk(child, depth+1, key in url_fields | payload_fields)
        elif isinstance(item, list):
            for child in item[:64]:yield from walk(child, depth+1)
    yield from walk(value, text_ok=True)


def _starts_with_json(text):
    """A raw card payload, not chat text that merely opens with "[引用消息…]" or "[CQ:at…]"."""
    text = _decode(text).lstrip()
    if not text.startswith(("{", "[", '"')):
        return False
    try:
        json.JSONDecoder().raw_decode(text)
    except ValueError:
        return False
    return True


def find_url(text):
    structured = isinstance(text, (dict, list))
    if not structured:
        text = str(text)[:32000]
        cq = re.search(r"\[CQ:json,data=", text)
        if cq:
            text = text[cq.end():]
            structured = True
        else:structured = _starts_with_json(text)
    values = _card_values(text) if structured else [_decode(text)]
    qq_share = None
    for value in values:
        match = LINK.search(value)
        if match:return _canonical(match[0])
        share = QQ_SHARE.search(value)
        if share:qq_share = _canonical(share[0])
        if not structured:
            bare = BARE_BV.search(value)
            if bare:return "https://www.bilibili.com/video/"+bare[0]
    if qq_share and structured and not re.search(r"哔哩哔哩|bilibili|1109937557", str(text)[:32000], re.I):return None
    return qq_share


def _canonical(url):
    url = url.rstrip("，。；,;)")
    if not url.startswith("http"):url = "https://"+url
    parsed = urlsplit(url)
    page = parse_qs(parsed.query).get("p", [""])[0]
    return "https://"+parsed.netloc+parsed.path+("?p="+page if page.isdecimal() else "")


def miniapp_text(value):
    url = find_url(value)
    return "[B站小程序视频："+url+"]" if url else ""


def _resolve_qq_share(url, *, timeout=6):
    """Only on demand; no browser/cookies, and no fetch during message receipt."""
    if not QQ_SHARE.fullmatch(url):return url
    import urllib.request
    class VideoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, fp, code, msg, headers, newurl):
            if urlsplit(newurl).hostname in {"m.q.qq.com", "b23.tv", "bilibili.com", "www.bilibili.com", "m.bilibili.com"}:
                return super().redirect_request(request, fp, code, msg, headers, newurl)
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.build_opener(VideoRedirect()).open(request, timeout=timeout) as response:
            redirected = find_url(response.geturl())
            if redirected and not QQ_SHARE.fullmatch(redirected):return redirected
            body = response.read(256*1024).decode("utf-8", errors="replace")
        found = LINK.search(_decode(body))
        if found:return _canonical(found[0])
    except OSError as exc:
        raise VideoError("QQ_MINIAPP_LINK_UNAVAILABLE") from exc
    raise VideoError("QQ_MINIAPP_VIDEO_LINK_MISSING")


_CARD_MARK = re.compile(r"\[卡片消息\]")
_CARD_TITLE = re.compile(r"^title:[ \t]*(.+?)[ \t]*$", re.M)
_CARD_SUMMARY = re.compile(r"^摘要:[ \t]*(?:\[QQ小程序\])?[ \t]*(.+?)[ \t]*$", re.M)
_CARD_BILIBILI = re.compile(r"^source:[ \t]*(?:哔哩哔哩|嗶哩嗶哩|bilibili)[ \t]*$|\[QQ小程序\][ \t]*(?:哔哩哔哩|嗶哩嗶哩)", re.M | re.I)
_GENERIC_TITLES = {"哔哩哔哩", "嗶哩嗶哩", "bilibili", "b站", "小程序"}


def miniapp_title(text):
    """Video title of a Bilibili mini-app card that arrived without any link.

    QQ's official bot API renders such a card as text (摘要/title/preview/source)
    and leaves out the jump URL, so the title is the only handle on the video.
    """
    text = html.unescape(str(text or "")[:8000])
    if not _CARD_MARK.search(text) or not _CARD_BILIBILI.search(text):
        return None
    for pattern in (_CARD_TITLE, _CARD_SUMMARY):
        for match in pattern.finditer(text):
            title = match[1].strip()
            if len(title) >= 4 and title.casefold() not in _GENERIC_TITLES:
                return title[:200]
    return None


def _same_title(a, b):
    import unicodedata
    norm = lambda value: "".join(unicodedata.normalize("NFKC", html.unescape(value)).split()).casefold()
    return norm(a) == norm(b)


def search_title(title, *, timeout=6):
    """Exact-title lookup on Bilibili's public search; only when a tool asks for it."""
    import http.cookiejar
    import urllib.parse
    import urllib.request
    agent = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    def get(url, referer):
        request = urllib.request.Request(url, headers={"User-Agent": agent, "Referer": referer})
        with opener.open(request, timeout=timeout) as response:
            return json.loads(response.read(512*1024).decode("utf-8", errors="replace"))
    try:
        # The search endpoint answers anonymous clients that carry a buvid3 cookie.
        spi = get("https://api.bilibili.com/x/frontend/finger/spi", "https://www.bilibili.com/")
        for key, name in (("b_3", "buvid3"), ("b_4", "buvid4")):
            value = (spi.get("data") or {}).get(key)
            if isinstance(value, str) and value:
                jar.set_cookie(http.cookiejar.Cookie(0, name, value, None, False, ".bilibili.com", True, True,
                                                     "/", True, False, None, False, None, None, {}))
        query = urllib.parse.urlencode({"search_type": "video", "keyword": title[:200], "page": 1})
        body = get("https://api.bilibili.com/x/web-interface/search/type?" + query, "https://search.bilibili.com/")
    except (OSError, ValueError) as exc:
        raise VideoError("QQ_MINIAPP_SEARCH_UNAVAILABLE") from exc
    for item in ((body.get("data") or {}).get("result") or [])[:20] if body.get("code") == 0 else []:
        if not isinstance(item, dict):
            continue
        found = re.sub(r"<[^>]+>", "", str(item.get("title", "")))
        bvid = str(item.get("bvid", ""))
        if re.fullmatch(r"BV[A-Za-z0-9]{10}", bvid) and _same_title(found, title):
            return "https://www.bilibili.com/video/" + bvid
    return None


def card_source(rows, message_id=None, *, timeout=6):
    """(row, error) for the newest linkless Bilibili card, its video found by exact title.

    The returned row carries the found link appended, so the normal viewing path
    (find_url, caching, feedback) treats it like a shared link.
    """
    for row in reversed(rows):
        if row.get("user_id") == "SELF" or (message_id and str(row.get("message_id")) != str(message_id)):
            continue
        title = miniapp_title(row.get("text", ""))
        if not title:
            continue
        url = search_title(title, timeout=timeout)
        if not url:
            return None, "QQ_MINIAPP_TITLE_NOT_FOUND"
        return dict(row, text=str(row.get("text", "")) + "\n[B站小程序视频：" + url + "]"), None
    return None, None


def normalize_cards(raw):
    def replace(match):
        if "com.tencent.multimsg" in match[0]:return match[0]
        url = find_url(match[0])
        label = "B站小程序视频" if "miniapp" in match[0].lower() else "B站视频"
        return "["+label+"："+url+"]" if url else match[0]
    return re.sub(r"\[CQ:(?:json|xml|markdown),[^\]]+\]", replace, raw)


def candidate(payload):
    rows, target = select_context(payload)
    url = find_url(target.get("text", ""))
    if url:return url, target
    if re.search(r"视频|链接|上面|刚才.*(?:发|看)|看看", str(target.get("text", ""))):
        for row in reversed(rows):
            url = find_url(row.get("text", ""))
            if url:return url, row
    return None, target


FEEDBACK_REVISION = 'qq-contextual-video-notes-v5'


def _feedback_text(value, limit):
    if not isinstance(value, str):
        return ''
    value = value[:5000]
    value = re.sub(r'\[(?:CQ:[^\]]+|QQ视频[^\]]*|B站(?:小程序)?视频[^\]]*)\]', ' ', value)
    value = re.sub(r'(?i)(?:https?://|//|www\.)[^\s<>\]\[“”"\']+', ' ', value)
    for pattern in (LINK, QQ_SHARE, BARE_BV):
        value = pattern.sub(' ', value)
    value = re.sub(
        r'(?i)\b(?:[a-z_]*openid|access[_-]?token|auth[_-]?token|token|authorization|'
        r'rkey|sign(?:ature)?|api[_-]?key|secret|password|cookie)["\']?\s*[:=：]\s*'
        r'(?:bearer\s+)?[^\s,;，；<>\]\}]+', ' ', value)
    value = re.sub(r'(?i)\b[a-f0-9]{32,}\b|\bBearer\s+[^\s,;]+', ' ', value)
    value = ' '.join(value.split())[:limit]
    return value.encode('utf-8')[:limit * 2].decode('utf-8', errors='ignore')


def _qq_excerpt(row, *, quoted=False):
    result = {'speaker': _feedback_text(row.get('speaker'), 60) or 'QQ未标注'}
    if body := _feedback_text(row.get('text'), 120 if quoted else 240):
        result['text'] = body
    if row.get('same_text_as') == '哈基米在本群的已发送回执':
        result['same_text_as'] = '哈基米在本群的已发送回执'
    attachments = row.get('attachments')
    if isinstance(attachments, list):
        item_labels = [_feedback_text(label, 100) for label in attachments[:2]]
        if any(item_labels):
            result['attachments'] = [label for label in item_labels if label]
    quotes = row.get('quotes')
    if not quoted and isinstance(quotes, list):
        result['quotes'] = [_qq_excerpt(item, quoted=True) for item in quotes[:2] if isinstance(item, dict)]
    return result


def feedback_input(payload, source=None):
    """Keep the selected turn's visible messages and QQ-attached excerpt distinct."""
    rows, target = select_context(payload)
    session = payload.get('session_key')
    ids = {str(payload[key]) for key in ('trigger_id', 'message_id') if payload.get(key)}
    trigger = next((row for row in reversed(rows) if row.get('user_id') != 'SELF'
                    and str(row.get('message_id')) in ids), target)
    if trigger.get('user_id') == 'SELF' or trigger.get('session_key', session) != session:
        trigger = {}
    question = _feedback_text(trigger.get('text'), 1200)
    request = dict(question=question or '请挑选视频中与这轮对话相关的画面和声音素材。', context=[])
    if not isinstance(session, str) or not session.startswith(('group:', 'private:')) or not trigger:
        return request

    group = session.startswith('group:')
    trigger_id = str(trigger.get('message_id') or '')
    reply_id = str(trigger.get('reply_to') or '')
    source_id = str(source.get('message_id') or '') if source else ''
    if source and source.get('session_key', session) != session:
        source_id = ''
    index = rows.index(trigger)
    earlier = rows[:index]
    at = trigger.get('received_at')
    def recent(row):
        received = row.get('received_at')
        return type(at) not in (int, float) or type(received) not in (int, float) or 0 <= at - received <= 600

    related_ids = {mid for mid in (reply_id, source_id) if mid and mid != trigger_id}
    required = [row for row in rows if row is trigger or str(row.get('message_id')) in related_ids]
    nearby = []
    if group:
        nearby = [row for row in earlier if row not in required and recent(row)]
    else:
        nearby = [row for row in earlier if row not in required and recent(row)
                  and row.get('user_id') in (trigger.get('user_id'), 'SELF')][-2:]
    nearby = nearby[-(12 - len(required)):]
    messages = [row for row in rows if row in required or row in nearby]
    positions = {str(row['message_id']): position for position, row in enumerate(messages, 1)
                 if row.get('message_id')}
    author_labels = {}
    for position, row in enumerate(messages, 1):
        own = row.get('user_id') == 'SELF'
        if own:
            speaker = '哈基米（本群已发送）' if group else '哈基米（本私聊已发送）'
        else:
            author = row.get('user_id') or ('unknown', position)
            number = author_labels.setdefault(author, len(author_labels) + 1)
            nickname = _feedback_text(row.get('nickname'), 40)
            label = f'群友{number}' if group else f'对话者{number}'
            speaker = label + (f'（{nickname}）' if nickname else '')
        item = {'sequence': position, 'speaker': speaker}
        if row is trigger:
            item['current_question'] = True
        elif body := _feedback_text(row.get('text'), 280):
            item['text'] = body
        if source_id and str(row.get('message_id')) == source_id:
            item['video_source'] = True
        if replied := positions.get(str(row.get('reply_to') or '')):
            if replied < position:
                item['reply_to'] = replied
        if len(item) > 2 or str(row.get('message_id')) in related_ids:
            request['context'].append(item)

    excerpt = trigger.get('qq_prior_messages')
    if group and isinstance(excerpt, list):
        request['qq_prior_messages'] = [_qq_excerpt(row) for row in excerpt[-10:] if isinstance(row, dict)]
    # Limit the actual UTF-8 JSON size, with room for the companion's video evidence.
    # Keep the question, the video share and its explicit reply target under pressure.
    required_positions = {index for index, row in enumerate(messages, 1) if row in required}
    optional = [item for item in request['context'] if item['sequence'] not in required_positions]
    while len(json.dumps(request, ensure_ascii=False).encode('utf-8')) > 12 * 1024:
        if optional:
            removed = optional.pop(0)
            request['context'].remove(removed)
            for item in request['context']:
                if item.get('reply_to') == removed['sequence']:
                    item.pop('reply_to')
        else:
            request['qq_prior_messages'].pop(0)
    return request


def receive_frame(report, output, base, session, request_id, owner=None):
    """Promote a validated worker file to the current session and turn."""
    feedback = report.get('feedback')
    shot = feedback.get('screenshot') if isinstance(feedback, dict) else None
    if not isinstance(shot, dict):
        return
    feedback.pop('screenshot', None)
    at = shot.get('timestamp')
    fact = next((item for item in report.get('evidence', []) if isinstance(item, dict)
                 and item.get('id') == shot.get('evidence_id')), {})
    start, end = fact.get('media_start'), fact.get('media_end')
    if (not isinstance(session, str) or not re.fullmatch(r'(?:group|private):[1-9][0-9]*', session)
            or not re.fullmatch(r'[a-f0-9]{64}', request_id) or shot.get('id') != 'F1'
            or type(at) not in (int, float) or not math.isfinite(at) or at < 0
            or fact.get('modality') not in ('video', 'mixed') or type(start) not in (int, float)
            or type(end) not in (int, float) or not start - .001 <= at <= end + .001
            or shot.get('evidence_id') not in feedback.get('evidence_ids', [])):
        return
    from hakimi.chat.image_permissions import VIDEO_FRAME_TTL, register_video_frame
    from PIL import Image
    root = Path(base).resolve() / 'state' / 'img_cache'
    try:
        if root.resolve() != root or root.is_symlink():
            return
        root.mkdir(parents=True, exist_ok=True)
        path = root / ('img_' + session.replace(':', '_') + '_video_' + request_id + '.jpg')
        if output.is_file() and not output.is_symlink():
            if not 16 <= output.stat().st_size <= 384 * 1024:
                return
            with Image.open(output) as image:
                if image.format != 'JPEG' or not 1 <= min(image.size) <= max(image.size) <= 640:
                    return
                image.load()
            with tempfile.NamedTemporaryFile(dir=root, suffix='.tmp', delete=False) as stream:
                staging = Path(stream.name)
                try:
                    stream.write(output.read_bytes())
                    stream.close()
                    staging.replace(path)
                finally:
                    staging.unlink(missing_ok=True)
        if path.is_symlink() or not path.is_file() or not 0 <= time.time() - path.stat().st_mtime < VIDEO_FRAME_TTL:
            return
        register_video_frame(session, owner or 'video:' + request_id, path, Path(base).resolve())
        feedback['screenshot'] = {'id': 'F1', 'timestamp': at, 'evidence_id': shot['evidence_id']}
        report['_frame_path'] = str(path)
    except (OSError, ValueError, sqlite3.Error, Image.DecompressionBombError):
        return


class VideoError(RuntimeError):
    pass


def companion_settings(base=ROOT):
    """(companion watcher config path, companion source dir) for this instance."""
    root = Path(base).resolve()
    root = root.parent if root.name == "official_test_runtime" else root
    settings = read_json_cached(root/"video_tools_config.json", {})
    return (settings.get("companion_config", "/opt/hakimi/bili_companion/deploy/watcher.json"),
            settings.get("companion_source", "/opt/hakimi/bili_companion/src"))


def prepare(payload, base=ROOT, *, timeout_seconds=180, is_active=None, source=None, owner=None):
    """Program delegation to the companion's actual A/V viewing, never another QQ model."""
    from hakimi.chat.turn_text import network_allowed
    if not network_allowed(payload,base):return None
    deadline = time.monotonic()+min(180,float(timeout_seconds))
    url, source = (find_url(source.get('text', '')), source) if source is not None else candidate(payload)
    if not url:
        return None
    if deadline-time.monotonic() < 2:
        return _diagnosed({"url":url,"error":"QQ_VIDEO_TIMEOUT"},'deadline_before_start')
    if is_active is not None and not is_active():
        return _diagnosed({"url":url,"error":"TURN_ALREADY_TAKEN_OVER"},'takeover')
    try:
        url = _resolve_qq_share(url,timeout=min(6,max(.1,deadline-time.monotonic()-1)))
    except VideoError as exc:
        return _diagnosed({"url":url,"error":"QQ_VIDEO_TIMEOUT" if time.monotonic() >= deadline else str(exc)},
                          'share_resolve')
    config, companion_source = companion_settings(base)
    feedback = feedback_input(payload, source)
    identity = json.dumps([FEEDBACK_REVISION,payload["session_key"],str(source.get("message_id") or ""),
        str(payload.get("trigger_id") or payload.get("message_id") or payload.get("turn_id") or ""),url,feedback],ensure_ascii=False)
    request_id = hashlib.sha256(identity.encode()).hexdigest()
    timeout = deadline-time.monotonic()
    if timeout < 2:
        return _diagnosed({"url":url,"error":"QQ_VIDEO_TIMEOUT"},'deadline_before_start',request_id)
    command = [sys.executable,"-m","bili_companion.runtime.qq_request","--config",str(config),
               "--request-id",request_id,"--url",url,"--timeout",str(max(1,timeout-1)), '--feedback-stdin']
    child_env = dict(os.environ)
    child_env["PYTHONPATH"] = str(companion_source)+(os.pathsep+child_env["PYTHONPATH"]
        if child_env.get("PYTHONPATH") else "")
    options = {"creationflags":getattr(subprocess,"CREATE_NO_WINDOW",0),"env":child_env}
    if os.name != "nt":
        options["start_new_session"] = True
    with tempfile.TemporaryDirectory(prefix='qq-video-result-') as directory:
        frame = Path(directory) / 'frame.jpg'
        command += ['--screenshot-path', str(frame)]
        report = _view_process(command, options, feedback, timeout, is_active, config, request_id, url)
        receive_frame(report, frame, base, payload['session_key'], request_id, owner)
        return report


def _diagnosed(report, stage=None, request_id=None, source=None, **extra):
    """Attach bounded out-of-band ``_diagnostics`` (log only, never model-visible).

    ``stage`` names where prepare failed; the companion's own optional top-level
    ``diagnostics`` (stage, http_status, provider_code, account, profile, failovers,
    model_request_ids) is passed through, its stage kept as ``companion_stage``.
    """
    try:
        from hakimi.core.tool_log import clean_diagnostics
        merged = {}
        if stage:
            merged['stage'] = stage
        if request_id:
            merged['request'] = request_id[:12]
        merged.update(extra)
        companion = source.get('diagnostics') if isinstance(source, dict) else None
        if isinstance(companion, dict):
            for key, value in companion.items():
                if key == 'stage' and stage:
                    key = 'companion_stage'
                merged.setdefault(key, value)
        cleaned = clean_diagnostics(merged)
        if cleaned and isinstance(report, dict):
            report['_diagnostics'] = cleaned
    except Exception:  # Diagnostics never change the viewing result.
        pass
    return report


def _view_process(command, options, feedback, timeout, is_active, config, request_id, url):
    stage, extra, stdout = 'spawn', {}, b''
    try:
        process = subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,**options)
        try:
            stdout,_ = process.communicate(input=json.dumps(feedback, ensure_ascii=False).encode('utf-8'), timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name != "nt":
                os.killpg(process.pid,signal.SIGTERM)
            else:
                process.terminate()
            try:
                stdout,_ = process.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                if os.name != "nt":
                    os.killpg(process.pid,signal.SIGKILL)
                else:
                    process.kill()
                stdout,_ = process.communicate()
            try:
                partial = json.loads(stdout)
            except (ValueError,TypeError):
                partial = None
            if not isinstance(partial,dict) or not partial.get('coverage'):
                partial = _saved_viewing_result(config,request_id)
            if not partial:
                return _diagnosed({"url":url,"request_id":request_id,"error":"QQ_VIDEO_TIMEOUT"},'timeout',request_id)
            if is_active is not None and not is_active():
                return _diagnosed({"url":url,"request_id":request_id,"error":"TURN_ALREADY_TAKEN_OVER"},
                                  'takeover',request_id,partial)
            return _diagnosed(partial,'timeout_partial',request_id,partial,**_result_codes(partial))
        if process.returncode:
            stage, extra = 'nonzero_exit', {'exit_code': process.returncode}
            raise ValueError("companion_failure")
        if len(stdout)>1024*1024:
            stage = 'oversize_stdout'
            raise ValueError("companion_failure")
        stage = 'invalid_result'
        report = json.loads(stdout)
        if not isinstance(report,dict):
            raise ValueError("companion_invalid_result")
        if is_active is not None and not is_active():
            return _diagnosed({"url":url,"request_id":request_id,"error":"TURN_ALREADY_TAKEN_OVER"},
                              'takeover',request_id,report)
        return _diagnosed(report,None,request_id,report,**_result_codes(report))
    except (OSError,ValueError):
        return _diagnosed({"url":url,"request_id":request_id,"error":"QQ_VIDEO_SERVICE_UNAVAILABLE"},
                          stage,request_id,_companion_json(stdout) if stage == 'nonzero_exit' else None,**extra)


def _result_codes(report):
    """Status codes already in the viewing result, so a failure is visible even without companion diagnostics."""
    feedback = report.get('feedback') if isinstance(report.get('feedback'), dict) else {}
    codes = dict(status=report.get('status'), error=report.get('error'), feedback_status=feedback.get('status'),
                 feedback_error=feedback.get('error'), feedback_model=feedback.get('model'))
    return {key: value for key, value in codes.items() if isinstance(value, str) and value}


def _companion_json(stdout):
    """The companion's result printed before a nonzero exit, for its diagnostics only."""
    try:
        value = json.loads(stdout) if stdout and len(stdout) <= 1024*1024 else None
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _saved_viewing_result(config,request_id):
    """Completed observations survive a hard deadline; never restart inference."""
    try:
        settings=json.loads(Path(config).read_text(encoding='utf-8'))
        path=Path(settings['state_dir'])/'qq_requests.sqlite3'
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            row=db.execute('SELECT result FROM qq_requests WHERE id=?',(request_id,)).fetchone()
        report=json.loads(row[0]) if row and row[0] else None
        if isinstance(report,dict) and report.get('coverage'):
            return dict(report,status='partial',warning='QQ_VIDEO_TIMEOUT')
    except (OSError,ValueError,KeyError,sqlite3.Error):pass
    return None


def notes_receipt(report, *, keep_frame_path=False):
    """Expose the contextual notes and optional frame, while keeping raw observations in the audit."""
    feedback = report.get('feedback')
    if not isinstance(feedback, dict) or not isinstance(feedback.get('video_notes'), str):
        return None
    result = {key: report[key] for key in ('ok', 'status', 'title', 'duration', 'coverage_status',
                                          'error', 'warning') if key in report}
    result['feedback'] = {key: feedback[key] for key in ('status', 'video_notes', 'screenshot', 'error')
                          if key in feedback}
    if keep_frame_path and '_frame_path' in report and 'screenshot' in result['feedback']:
        result['_frame_path'] = report['_frame_path']
    if not feedback['video_notes'].strip():
        segments = observed_segments(report)
        if segments:
            result['observed_segments'] = segments
            result['segments_note'] = SEGMENTS_NOTE
    return result


SEGMENTS_NOTE = ('收尾总结这一步没成功，但视频已经实际看过：observed_segments是逐段看到/听到的记录'
                 '（秒数为视频内时间）。照这些内容回答，别说打不开或没看；没覆盖到的部分不要编。')
SEGMENT_TEXT_LIMIT, SEGMENTS_TOTAL_LIMIT = 300, 2400


def observed_segments(report):
    """The video bot's own per-chunk observations, bounded and in time order, for when the summary failed."""
    rows = [row for row in report.get('summaries') or () if isinstance(row, dict)
            and isinstance(row.get('text'), str) and row['text'].strip()
            and isinstance(row.get('start'), (int, float)) and isinstance(row.get('end'), (int, float))]
    rows.sort(key=lambda row: row['start'])
    if not rows:
        return []
    # Shorten every chunk evenly so the ending survives as well as the opening.
    limit = max(40, min(SEGMENT_TEXT_LIMIT, SEGMENTS_TOTAL_LIMIT // len(rows)))
    if limit * len(rows) > SEGMENTS_TOTAL_LIMIT:
        step = len(rows) / (SEGMENTS_TOTAL_LIMIT // limit)
        rows = [rows[int(i * step)] for i in range(SEGMENTS_TOTAL_LIMIT // limit - 1)] + [rows[-1]]
    return [dict(start=round(row['start'], 1), end=round(row['end'], 1), text=row['text'].strip()[:limit])
            for row in rows]


def brief(report):
    if not report:
        return None
    compact = notes_receipt(report)
    if compact is not None:
        return compact
    # Older reports and configurations without Sol retain the timeline receipt.
    keys = ("feedback","overview","chapters","overview_evidence_ids","coverage_status","coverage_fraction","unobserved_intervals",
            "view_mode","processed_seconds","elapsed_seconds","synthesis_status","planned_segments",
            "url","request_id","source","funding","status","bvid","part","title","duration",
            "error","warning","error_type","error_detail","error_features","error_stage","http_status","coverage","sampled_intervals","summaries","missing_modalities",
            "memory_saved","limitations","cached","observations_cached")
    result = {key:report[key] for key in keys if key in report}
    result["evidence"] = [{key:item[key] for key in
        ("id","text","media_start","media_end","modality","attribution","confidence") if key in item}
        for item in report.get("evidence",[])]
    return result


def images(report, payload, base):
    frames = selected_frames(['F1'], report, payload.get('session_key'), base)
    if not frames:
        return []
    from hakimi.models.fallback_media import _encode_image
    image = _encode_image(Path(frames[0]['path']), 'F1', '')
    return [image] if image else []


def selected_frames(ids, report, session, base):
    path = (report or {}).get('_frame_path')
    feedback = (report or {}).get('feedback')
    shot = feedback.get('screenshot') if isinstance(feedback, dict) else None
    if 'F1' not in (ids or ()) or not isinstance(path, str) or not shot:
        return []
    from hakimi.chat.image_permissions import allowed_images_for_session
    if path in allowed_images_for_session(session, Path(base).resolve()):
        return [dict(shot, path=path)]
    return []


def inspect_for_primary(payload, base, is_active=None, *, timeout_seconds=180, source=None, owner=None):
    report = prepare(payload,base,is_active=is_active,timeout_seconds=timeout_seconds,source=source,owner=owner)
    result = brief(report)
    if result is not None:
        frames = selected_frames(['F1'], report, payload.get('session_key'), base)
        if frames:
            result['key_frames'] = frames
    return result
