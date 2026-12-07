"""Gemini function declarations for the Vertex session and the tools.call dispatcher unwrap."""
from __future__ import annotations

import copy
import json


def dispatched(part):
    """Unwrap a tools.call part into the call it stands for; other parts are returned unchanged."""
    from hakimi.prompt.tool_selection import DISPATCH
    call = part.get('functionCall') if isinstance(part, dict) else None
    if not call or call.get('name') != DISPATCH:
        return part
    args = call.get('args') if isinstance(call.get('args'), dict) else {}
    inner = args.get('args', None)
    if isinstance(inner, str):
        try:
            inner = json.loads(inner)
        except ValueError:
            inner = None
    if inner is None:  # Arguments given flat next to name.
        inner = {key: value for key, value in args.items() if key != 'name'}
    name = args.get('name') if isinstance(args.get('name'), str) else ''
    unwrapped = {'name': '' if name == DISPATCH else name, 'args': inner if isinstance(inner, dict) else {}}
    if 'id' in call:
        unwrapped['id'] = call['id']
    return dict(part, functionCall=unwrapped, _wire=DISPATCH)


def declarations(names=None):
    from hakimi.prompt.tool_catalog import TOOLS
    from hakimi.web.public_pages import TOOLS as WEB_TOOLS
    rows = [{'name': item['name'], 'description': item['description'],
             'parametersJsonSchema': copy.deepcopy(item['inputSchema'])} for item in TOOLS]
    for row in rows:
        if row['name'] == 'images.list':
            row['description'] = '列出本轮允许读取的图片代号；用image.read读取所需图片内容。'
        elif row['name'] == 'tools.list':
            row['description'] = '需要其他工具时查看名称；传入tool_name可查询完整参数并启用该工具。'
        elif row['name'] == 'voice.speak':
            # The name identifies the action. Keep only the argument and its real limit.
            row.pop('description')
            argument = row['parametersJsonSchema']['properties']['text']
            argument.pop('description', None)
            argument['maxLength'] = 80
    from hakimi.persona.prompt_language import schema as positive_schema
    rows = positive_schema(rows)
    rows = rows + positive_schema([copy.deepcopy(item) for item in WEB_TOOLS if item['name'] not in {row['name'] for row in rows}]) + [{'name': 'image.read', 'description': '读取images.list返回的图片，实际图片内容会直接提供给你。', 'parametersJsonSchema': {'type':'object','properties':{'path':{'type':'string','description':'图片代号，如群友发图#后的几位'}},'required':['path']}}]
    from hakimi.prompt.tool_selection import DISPATCH
    if names is not None and DISPATCH in names:
        # Slim layout: one stable dispatcher instead of per-turn declarations.
        for row in rows:
            if row['name'] == 'tools.list':
                row['description'] = '查看可用工具名；传入tool_name查询完整参数，再用tools.call调用。'
        rows.append({'name': DISPATCH,
                     'description': '调用资料末尾“其他工具”里的工具：name填工具名，args填参数对象。',
                     'parametersJsonSchema': {'type': 'object', 'properties': {
                         'name': {'type': 'string', 'description': '工具名'},
                         'args': {'type': 'object', 'description': '该工具的参数'}}, 'required': ['name']}})
    rows = [row for row in rows if names is None or row['name'] in names]
    for row in rows:
        if 'description' in row:
            row['description'] = row['description'].strip()
        schema = row['parametersJsonSchema']
        properties = schema.get('properties', {})
        required = schema.get('required', [])
        if not properties:
            schema.pop('properties', None)
        if not required:
            schema.pop('required', None)
        for name, spec in properties.items():
            if 'description' not in spec:
                continue
            description = spec['description'].strip()
            if name not in required:
                description = description.removeprefix('可选：')
            if row['name'] == 'math.send' and name == 'markdown':
                description = description.removesuffix('PowerShell用单引号保留$与反斜杠')
            spec['description'] = description
    return rows
