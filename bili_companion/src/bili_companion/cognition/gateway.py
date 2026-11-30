"""Independent, fixed-loopback GenAI REST transport for the existing TLS gateway.

Only the key and CA paths are configured. No QQ imports, tools, proxy, redirects,
prompt logging, retries, SDK, or credential-bearing subprocess arguments.
"""
import json
import math
from pathlib import Path
import re
import ssl
import urllib.error
import urllib.request

HYDROGEN = 'gemini-4-hydrogen'
NATIVE_VIDEO_MODEL = 'gemini-3.5-flash-lite'
MODELS = {NATIVE_VIDEO_MODEL, HYDROGEN}
RETIRED_MODEL = re.compile(r'(?:^|[/:])gemini[-_.]3[._-]8[-_.]flash(?:$|[-_.:/])', re.I)
INTERLEAVED_SPEECH = 'interleaved_speech'
BASE_URL = 'https://127.0.0.1:18765'
NATIVE_VIDEO_SOURCES = {'video': 'native-video-frames', 'audio': 'native-video-audio'}


def hydrogen_mp4(model, media_mode):
    return model == HYDROGEN and media_mode == 'mp4_image_url'


class CognitionUnavailable(RuntimeError):
    def __init__(self, code='model_unavailable'):
        self.code = code
        super().__init__(code)


def retired_model(model):
    return isinstance(model, str) and RETIRED_MODEL.search(model) is not None


def reject_retired_model(model):
    if retired_model(model):
        raise CognitionUnavailable('provider_model_retired')


def hydrogen_relay_video(model, media_mode):
    return hydrogen_mp4(model, media_mode) or (
        model in {HYDROGEN, 'gemini-4-hydrogen-high'} and media_mode == INTERLEAVED_SPEECH)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise CognitionUnavailable('model_redirect')


class GatewayClient:
    @classmethod
    def for_hydrogen(cls, config):
        key, ca = Path(config['gateway_key_file']), Path(config['gateway_ca_file'])
        if not key.is_file() or not ca.is_file():
            raise ValueError('Hydrogen gateway credentials unavailable')
        return cls(key, ca)

    def __init__(self, key_file, ca_file, *, timeout=90):
        self.key_file, self.ca_file = Path(key_file), Path(ca_file)
        if not 1 <= timeout <= 180:
            raise ValueError('timeout outside 1..180 seconds')
        self.timeout = timeout
        self.last_http_status = None
        self.rejected_fields = ()

    def _request(self, model, method, payload):
        reject_retired_model(model)
        if model not in MODELS or method not in {'countTokens', 'generateContent'}:
            raise ValueError('unsupported model or method')
        try:
            key = self.key_file.read_bytes().strip()
            if not re.fullmatch(rb'[A-Za-z0-9._~+/=-]{1,4096}', key):
                raise CognitionUnavailable('model_credentials_invalid')
            context = ssl.create_default_context(cafile=str(self.ca_file))
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(context=context), _NoRedirect())
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
            if len(body) > 24*1024*1024:
                raise CognitionUnavailable('model_request_too_large')
            url = f'{BASE_URL}/v1beta/models/{model}:{method}'
            request = urllib.request.Request(url, data=body, method='POST', headers={
                'Content-Type':'application/json', 'Authorization':'Bearer '+key.decode('ascii')})
            with opener.open(request, timeout=self.timeout) as response:
                if response.geturl() != url:
                    raise CognitionUnavailable('model_redirect')
                raw = response.read(2*1024*1024+1)
            if len(raw) > 2*1024*1024:
                raise CognitionUnavailable('model_response_too_large')
            result = json.loads(raw)
            if type(result) is not dict:
                raise CognitionUnavailable('model_response_invalid')
            return result
        except CognitionUnavailable:
            raise
        except urllib.error.HTTPError as exc:
            self.last_http_status = exc.code
            try:
                error = json.loads(exc.read(65536)).get('error', {})
                message = str(error.get('message', ''))
                # Diagnostics carry schema field NAMES only, never request values,
                # upstream messages, model output, key or response body.
                self.rejected_fields = tuple(re.findall(r'Unknown name ["\']([A-Za-z_][A-Za-z0-9_]*)["\']', message))
            except Exception:
                self.rejected_fields = ()
            code = 'model_auth' if exc.code in {401,403} else 'model_quota' if exc.code == 429 else 'model_http_error'
            exc.close()
            raise CognitionUnavailable(code) from None
        except Exception:
            raise CognitionUnavailable() from None

    @staticmethod
    def _local_media_tokens(contents):
        """Split audio/video inlineData out of contents and bound its tokens locally.

        The count only feeds a budget reservation, so uploading a multi-MB base64 clip
        just to count it is wasteful. Media is bounded conservatively instead: 258
        tokens per sampled frame (the default-resolution cost, above the low-resolution
        cost) and 32 tokens per audio second; duration defaults to the 60 s chunk cap.
        Unknown inline media stays in the remote count.
        """
        duration = 60.
        for content in contents:
            for part in content.get('parts', []):
                text = part.get('text')
                if type(text) is str and text.startswith('{'):
                    try:
                        value = json.loads(text).get('duration')
                    except (ValueError, AttributeError):
                        continue
                    if type(value) in (int, float) and 0 < value <= 60:
                        duration = float(value)
        remote, local = [], 0
        for content in contents:
            parts = []
            for part in content.get('parts', []):
                inline = part.get('inlineData')
                mime = inline.get('mimeType') if type(inline) is dict else None
                if type(mime) is str and mime.startswith('video/'):
                    fps = (part.get('videoMetadata') or {}).get('fps', 1)
                    fps = float(fps) if type(fps) in (int, float) and 0 < fps <= 24 else 24.
                    local += math.ceil(duration*fps)*258 + math.ceil(duration)*32
                elif type(mime) is str and mime.startswith('audio/'):
                    local += math.ceil(duration)*32
                else:
                    parts.append(part)
            if parts:
                remote.append(dict(content, parts=parts))
        if not remote:
            remote = [{'role':'user', 'parts':[{'text':'.'}]}]
        return remote, local

    def prepare_payload(self, model, payload):
        if model != HYDROGEN or '_prepared_hydrogen_media' in payload:
            return payload
        if not any(part.get('inlineData', {}).get('mimeType') == 'video/mp4'
                   for content in payload.get('contents', []) for part in content.get('parts', [])):
            return payload
        from .frame_speech_interleaved import SYSTEM_NOTE, inline_media_parts

        contents = []
        # Count original textual instructions locally plus the converter's
        # conservative bound for every image, audio block and generated label.
        instruction = payload.get('systemInstruction', {})
        upper = len(json.dumps(instruction, ensure_ascii=False).encode('utf-8'))
        upper += len(SYSTEM_NOTE.encode('utf-8')) + 1024
        media_sources = {'video': 'local-timestamped-frames', 'audio': 'unavailable'}
        for content in payload.get('contents', []):
            parts = []
            for part in content.get('parts', []):
                blob = part.get('inlineData', {})
                if blob.get('mimeType') != 'video/mp4':
                    upper += len(json.dumps(part, ensure_ascii=False).encode('utf-8'))
                    parts.append(part)
                    continue
                timeline, media_upper, speech = inline_media_parts(blob)
                upper += media_upper
                if speech:
                    media_sources['audio'] = 'local-wenet-interval-transcript'
                for block in timeline:
                    kind = block['type']
                    if kind == 'text':
                        parts.append({'text': block['text']})
                    elif kind == 'image_url':
                        data = block['image_url']['url'].removeprefix('data:image/jpeg;base64,')
                        parts.append({'inlineData': {'mimeType': 'image/jpeg', 'data': data}})
                    elif kind == 'input_audio':
                        parts.append({'inlineData': {'mimeType': 'audio/wav', 'data': block['input_audio']['data']}})
                    else:
                        raise CognitionUnavailable('video_timeline_invalid')
            contents.append(dict(content, parts=parts))
        generation = dict(payload.get('generationConfig', {}))
        generation.setdefault('thinkingConfig', {'thinkingLevel': 'LOW'})
        return dict(payload, contents=contents, systemInstruction=dict(instruction, parts=[
            *instruction.get('parts', []), {'text': SYSTEM_NOTE}]), generationConfig=generation,
            _prepared_hydrogen_media={'sources': media_sources, 'input_upper': upper})

    def count_tokens(self, model, payload):
        payload = self.prepare_payload(model, payload)
        media = payload.get('_prepared_hydrogen_media')
        if media is not None:
            total = media['input_upper']
        else:
            request = {key:value for key,value in payload.items()
                if key in {'contents','systemInstruction','generationConfig'}}
            local = 0
            if type(request.get('contents')) is list:
                request['contents'], local = self._local_media_tokens(request['contents'])
            result = self._request(model, 'countTokens', request)
            total = result.get('totalTokens')
            if type(total) is not int or not 0 <= total <= 200_000:
                raise CognitionUnavailable('model_token_count_invalid')
            total += local
        if total > 200_000:
            raise CognitionUnavailable('model_token_count_invalid')
        return total

    def generate(self, model, payload):
        payload = self.prepare_payload(model, payload)
        media = payload.get('_prepared_hydrogen_media')
        if media is not None:
            payload = {key: value for key, value in payload.items() if key != '_prepared_hydrogen_media'}
        result = self._request(model, 'generateContent', payload)
        if media is not None:
            result['_media_sources'] = media['sources']
        elif model == NATIVE_VIDEO_MODEL and any(
            part.get('inlineData', {}).get('mimeType') == 'video/mp4'
            for content in payload.get('contents', []) for part in content.get('parts', [])
        ):
            result['_media_sources'] = dict(NATIVE_VIDEO_SOURCES)
        return result
