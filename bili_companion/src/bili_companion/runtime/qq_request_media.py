"""Video identity resolution and the continuous viewing timeline of a QQ request."""
from collections import deque
import math
import os
import re
from urllib.parse import parse_qs, urlsplit
import urllib.request


def video_identity(url, platform):
    """Resolve supported public shares into a BV and explicit part, never media hosts."""
    if re.fullmatch(r'BV[A-Za-z0-9]{10}', str(url)):
        return url, 1
    parsed = urlsplit(str(url))
    if (parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port
            or parsed.hostname not in {'b23.tv','bilibili.com','www.bilibili.com','m.bilibili.com'}):
        raise ValueError('unsupported_video_url')
    if parsed.hostname == 'b23.tv':
        if not re.fullmatch(r'/[A-Za-z0-9]+/?', parsed.path):
            raise ValueError('invalid_short_link')
        class VideoResolved(Exception):
            pass

        class Redirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, request, fp, code, msg, headers, newurl):
                p = urlsplit(newurl)
                if (p.scheme != 'https' or p.hostname not in {'b23.tv','bilibili.com','www.bilibili.com','m.bilibili.com'}
                        or p.username or p.password or p.port):
                    raise ValueError('unsupported_video_redirect')
                if p.hostname != 'b23.tv' and re.fullmatch(r'/video/(BV[A-Za-z0-9]{10}|av[0-9]+)/?', p.path):
                    fp.close()
                    raise VideoResolved(newurl)
                return super().redirect_request(request, fp, code, msg, headers, newurl)
        try:
            with urllib.request.build_opener(Redirect()).open(
                    urllib.request.Request(url, headers={'User-Agent':'Mozilla/5.0'}), timeout=10) as response:
                resolved = response.geturl()
        except VideoResolved as found:
            resolved = str(found)
        if urlsplit(resolved).hostname == 'b23.tv':
            raise ValueError('unresolved_short_link')
        return video_identity(resolved, platform)
    match = re.fullmatch(r'/video/(BV[A-Za-z0-9]{10}|av[0-9]+)/?', parsed.path)
    if not match:
        raise ValueError('invalid_video_path')
    page = parse_qs(parsed.query).get('p', ['1'])[0]
    if not page.isdecimal() or not 1 <= int(page) <= 1000:
        raise ValueError('invalid_video_part')
    identity = match[1]
    if identity.startswith('av'):
        body = platform._json('api.bilibili.com', '/x/web-interface/view', {'aid':int(identity[2:])})
        identity = (body.get('data') or {}).get('bvid') if body.get('code') == 0 else None
        if not re.fullmatch(r'BV[A-Za-z0-9]{10}', str(identity)):
            raise ValueError('video_identity_unavailable')
    return identity, int(page)


VIEW_REVISION='continuous-v1'
MEDIA_RESOLVER_REVISION='short-side-dash-v2'
RESOLUTION_RETRY_DELAYS=(1,3)
RECOVERY_BACKOFF_SECONDS=30
MAX_RESOLUTION_RECOVERIES=1


def _transient_resolution(report):
    if report.get('error_stage') not in {'resolve_identity','resolve_media'}:return False
    if set(report.get('error_features',[])) & {'http_403','http_404','http_412','risk_control','login_required'}:return False
    return (report.get('http_status') in {408,425,429,500,502,503,504}
        or report.get('error_detail') in {'network','extractor_timeout'}
        or report.get('error_type') in {'URLError','TimeoutError'}
        or 'network_timeout' in report.get('error_features',[]))


def _owner_alive(pid):
    if not isinstance(pid,int) or pid<=0:return False
    if os.name=='nt':return True  # Never use Windows os.kill as a liveness probe.
    try:os.kill(pid,0)
    except ProcessLookupError:return False
    except (PermissionError,OSError):return True
    return True


def intervals(duration):
    """Continuous <=30s A/V, with overlap for codec boundary rounding."""
    if not math.isfinite(duration) or duration < 1:
        raise ValueError('video_duration_unavailable')
    count=math.ceil(duration/29.5)
    width=duration/count
    return [(i*width,min(duration,(i+1)*width+.5)-i*width) for i in range(count)]


def timeline_order(count):
    """Fill the whole timeline progressively if the request cannot finish."""
    if count < 1:return []
    result=[0]
    if count>1:result.append(count-1)
    pending=deque([(1,count-2)])
    while pending:
        left,right=pending.popleft()
        if left>right:continue
        middle=(left+right)//2;result.append(middle)
        pending.extend(((left,middle-1),(middle+1,right)))
    return result


def coverage_state(duration,clips):
    merged=[]
    for clip in sorted(clips,key=lambda c:c['start']):
        start,end=max(0,clip['start']),min(duration,clip['end'])
        if merged and start<=merged[-1][1]+1e-6:merged[-1][1]=max(merged[-1][1],end)
        else:merged.append([start,end])
    gaps=[];position=0
    for start,end in merged:
        if start-position>.001:gaps.append({'start':round(position,3),'end':round(start,3)})
        position=max(position,end)
    if duration-position>.001:gaps.append({'start':round(position,3),'end':round(duration,3)})
    seconds=sum(end-start for start,end in merged)
    return dict(coverage_status='complete' if not gaps else 'partial',
        coverage_fraction=round(min(1,seconds/duration),6),processed_seconds=round(seconds,3),
        unobserved_intervals=gaps)
