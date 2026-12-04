"""Translate bounded chat requests (text, images, audio, tools) into OpenAI Responses SSE."""
import json
import re

from .gateway import CognitionUnavailable


# The relay reports some upstream failures as a normal completed message.
_RELAY_ERROR_TEXT = re.compile(r'\s*⚠\s*[A-Z][A-Z_]+ \(code \d{3}\)')


def _parts(content, role):
    if content is None:
        return []
    if isinstance(content, str):
        content = [{'type': 'text', 'text': content}] if content else []
    kind = 'output_text' if role == 'assistant' else 'input_text'
    parts = []
    for part in content:
        if part['type'] == 'text':
            parts.append({'type': kind, 'text': part['text']})
        elif part['type'] == 'image_url' and role != 'assistant':
            image = part['image_url']
            item = {'type': 'input_image', 'image_url': image['url']}
            if image.get('detail'):
                item['detail'] = image['detail']
            parts.append(item)
        elif part['type'] == 'input_audio' and role != 'assistant':
            parts.append({'type': 'input_audio', 'input_audio': dict(part['input_audio'])})
        else:
            raise CognitionUnavailable('provider_media_unsupported')
    return parts


def _tool_output(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if any(part.get('type') != 'text' for part in content):
            raise CognitionUnavailable('provider_media_unsupported')
        return ''.join(part['text'] for part in content)
    return json.dumps(content, ensure_ascii=False)


def request_body(chat):
    inputs = []
    for message in chat['messages']:
        role = message['role']
        if role == 'tool':
            inputs.append({'type': 'function_call_output', 'call_id': message['tool_call_id'],
                           'output': _tool_output(message.get('content'))})
            continue
        parts = _parts(message.get('content'), role)
        if parts:
            inputs.append({'role': role, 'content': parts})
        for call in message.get('tool_calls') or []:
            function = call['function']
            inputs.append({'type': 'function_call', 'call_id': call['id'], 'name': function['name'],
                           'arguments': function.get('arguments') or '{}'})
    limit = next(chat[key] for key in ('max_output_tokens', 'max_tokens', 'max_completion_tokens') if key in chat)
    body = {'model': chat['model'], 'input': inputs, 'stream': True, 'max_output_tokens': limit}
    if 'store' in chat:
        body['store'] = chat['store']
    if chat.get('tools'):
        body['tools'] = [{'type': 'function', 'name': tool['function']['name'],
                          'description': tool['function'].get('description', ''),
                          'parameters': tool['function'].get('parameters') or {'type': 'object', 'properties': {}}}
                         for tool in chat['tools']]
    if 'reasoning_effort' in chat:
        body['reasoning'] = {'effort': chat['reasoning_effort']}
    if 'response_format' in chat:
        body['text'] = {'format': chat['response_format']}
    return body


def chat_event(event):
    """The chat-shaped result of a terminal SSE event, None for other events."""
    if event.get('type') in ('response.completed', 'response.incomplete'):
        return _chat(event['response'])
    if event.get('type') in ('error', 'response.failed') or 'error' in event:
        raise CognitionUnavailable('provider_responses_error')
    return None


def chat_response(raw):
    if raw.lstrip().startswith(b'{'):
        return _chat(json.loads(raw))
    for line in reversed(raw.splitlines()):
        if not line.startswith(b'data:'):
            continue
        data = line[5:].strip()
        if not data or data == b'[DONE]':
            continue
        value = chat_event(json.loads(data))
        if value is not None:
            return value
    raise CognitionUnavailable('provider_responses_incomplete')


def _chat(response):
    status = response.get('status')
    if status not in ('completed', 'incomplete'):
        raise CognitionUnavailable('provider_responses_error')
    content = []
    calls = []
    for item in response.get('output', []):
        if item.get('type') == 'message':
            content.extend(part['text'] for part in item.get('content', []) if part.get('type') == 'output_text')
        elif item.get('type') == 'function_call':
            calls.append({'id': item['call_id'], 'type': 'function',
                          'function': {'name': item['name'], 'arguments': item.get('arguments') or '{}'}})
    text = ''.join(content)
    if not calls and _RELAY_ERROR_TEXT.match(text):
        raise CognitionUnavailable('provider_responses_error')
    usage = response.get('usage') or {}
    incoming = usage.get('input_tokens_details') or {}
    outgoing = usage.get('output_tokens_details') or {}
    receipt = {field: usage[field] for field in ('actual_cost_usd', 'actual_cost', 'currency', 'cost') if field in usage}
    finish = 'length' if status == 'incomplete' else 'tool_calls' if calls else 'stop'
    return {
        'model': response.get('model'),
        'choices': [{'message': {'content': text, 'tool_calls': calls}, 'finish_reason': finish}],
        'usage': {'prompt_tokens': usage.get('input_tokens'), 'completion_tokens': usage.get('output_tokens'),
                  'total_tokens': usage.get('total_tokens'),
                  'prompt_tokens_details': {'cached_tokens': incoming.get('cached_tokens')},
                  'completion_tokens_details': {'reasoning_tokens': outgoing.get('reasoning_tokens', 0)}, **receipt}
    }
