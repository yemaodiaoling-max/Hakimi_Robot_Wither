"""One QQ turn on the Vertex session: request loop, tool loop, reply submission and turn audit."""
from __future__ import annotations

import copy
from http.client import HTTPException
import json
import random
import subprocess
import time

from hakimi.chat.reply_format import tool_diagnostic
from hakimi.models.vertex_declarations import declarations, dispatched
from hakimi.models.vertex_model import QQ_REPLY_WAIT_FACTOR


class VertexTurnMixin:
    """The ``generate`` turn loop of ``VertexSession``."""

    def generate(self, prompt, coordinator, claim, *, timeout=None):
        limit = self.timeout if timeout is None else timeout
        if timeout is None and getattr(self, '_qq_vertex_reply', False) and not getattr(self, '_video_turn', False):
            limit *= QQ_REPLY_WAIT_FACTOR
        if isinstance(limit, bool) or not isinstance(limit, (int, float)) or not limit > 0:
            raise ValueError('turn timeout must be a positive number')
        from hakimi.prompt.prompt_budget import estimate_tokens
        from hakimi.prompt.prompt_compaction import compact_tool_result
        deadline = time.monotonic() + limit
        if self.resume:
            previous, self.resume = self.resume, None
            self.turns = previous.get('turns', 0)
            self.usage = previous.get('usage', {})
            self.context_estimate = previous.get('context_estimate', 0)
            self.conversation_id = previous['conversation_id']
        # The prompt already contains current context and memory. Each QQ event
        # starts fresh; only its own tool loop retains model parts/signatures.
        self.contents = []
        self.context_estimate = 0
        usage = {}
        actual_requests = []
        routing_error = None
        self.last_error = None
        texts = []
        submitted = False
        skipped = False
        review = isinstance(claim['payload'].get('internal_review'), dict)
        from hakimi.prompt.tool_selection import (discoverable_names, remember_tools,
                                                  select_names, sticky_names)
        from hakimi.core.tool_log import log_tool_call
        from hakimi.tools.drawing_intent import TOOL as DRAW_TOOL, requested as drawing_request
        from hakimi.tools.drawing_turn import (DRAWING_REPAIR_NOTE, DRAWING_UNCONFIRMED_REPLY,
                                               claims_completed_drawing)
        drawing_requested = drawing_request(claim['payload']) is not None
        drawing_repaired = drawing_cooldown = drawing_uncertain = False
        all_names = {row['name'] for row in declarations()}
        progress = getattr(self, '_carbon_progress', None)
        routing = claim.get('task_model_routing') or {}
        # Set every turn, so a light turn never carries over to the next one.
        self._turn_model = (routing.get('model') if routing.get('lane') == 'lite' and routing.get('model')
                            and not review and not progress and not drawing_requested else None)
        research = (bool(progress) or routing.get('reason') == 'source_research'
                    or 'gemini-4-carbon' in (routing.get('model'), self.env.get('AGY_LLM_GATEWAY_MODELS')))
        active_names = select_names(claim['payload'], all_names, self.cwd,
                                    hints=claim.get('_prompt_tool_hints', ()), research=research)
        from hakimi.models.aux_config import tool_layout
        try:
            slim = not review and not research and tool_layout(self.cwd) == 'slim'
        except Exception:  # An optional layout must never stop a turn.
            slim = False
        tail_names = []
        if slim:
            # Fixed declarations for every turn; this turn's extra tools follow the context.
            from hakimi.prompt.tool_selection import DISPATCH, slim_layout, tail_note
            available_names = discoverable_names(claim['payload'], all_names, active_names) | {DISPATCH}
            declared, tail_names = slim_layout(claim['payload'], all_names, active_names,
                                               routed=claim.get('_routed_tools', ()),
                                               lite=bool(self._turn_model))
            active_names = set(declared)
        else:
            # Tools lead the cached prefix: keep the session's recent tools declared.
            active_names = sticky_names(claim['payload'], all_names, active_names, self.cwd,
                                        research=research)
            available_names = discoverable_names(claim['payload'], all_names, active_names)
        shown_names = set(active_names) | set(tail_names)
        from hakimi.models.memory_retrieval import MemoryRetrieval
        retrieval = MemoryRetrieval()
        def remaining():
            value = deadline - time.monotonic()
            if value <= 0:
                raise TimeoutError('model_response_timeout')
            return value
        def tool_remaining():
            if progress:
                return progress.remaining()
            value = remaining()
            return self.timeout if value == float('inf') else value
        try:
            self._progress = progress.touch if progress else lambda: coordinator.record_progress(claim['token'])
            if not coordinator.enable_post_reply(claim['token']):
                raise RuntimeError('vertex_turn_ownership_lost')
            if (not review and not research and (claim.get('_decision') or {}).get('reply') is False):
                # The decision model judged this proactive turn not worth a reply:
                # end it as a normal skip before any Vertex request.
                receipt = self.tool_runner('reply.skip', {}, claim, tool_remaining())
                if not receipt.get('error') and receipt.get('ok', True):
                    log_tool_call(self.cwd, 'reply.skip', 'decision_gate', provider='decision',
                                  trigger_id=claim.get('trigger_id') or claim['payload'].get('trigger_id', ''))
                    self.note('ready')
                    return dict(status='SUCCESS', response='', reply_submitted=False, decision_skipped=True,
                                usage=dict(input_tokens=0, cached_input_tokens=0, output_tokens=0,
                                           total_tokens=0, raw={}),
                                conversation_id=self.conversation_id, num_turns=self.turns)
            parts = [{'text': prompt}] + self.image_loader(claim)
            if slim:
                parts.append({'text': tail_note(declarations(set(tail_names)))})
            self.contents.append({'role': 'user', 'parts': parts})
            self.context_estimate += estimate_tokens(prompt)
            self.note('running')
            while True:
                if not coordinator.record_progress(claim['token']):
                    raise RuntimeError('vertex_turn_ownership_lost')
                # Exhausted retrieval tools stay declared (stable cached prefix);
                # MemoryRetrieval.run answers their calls with retrieval_round_limit.
                names = set(active_names)
                if progress:
                    progress.remaining()
                    names = progress.prepare(names, self.contents)
                request_started = time.monotonic()
                for attempt in range(2):
                    if not coordinator.check_token(claim['token'], 'gemini'):
                        raise RuntimeError('vertex_turn_ownership_lost')
                    if not progress and self.env.get('AGY_LLM_GATEWAY_MODELS') == 'gemini-4-carbon':
                        if not coordinator.record_progress(claim['token'], wait_seconds=200):
                            raise RuntimeError('vertex_turn_ownership_lost')
                    self._request_attempt = attempt + 1
                    try:
                        value = self.transport({'contents': copy.deepcopy(self.contents),
                            'tools': [{'functionDeclarations': declarations(names)}],
                            'generationConfig': {'thinkingConfig': {'thinkingLevel': 'LOW'}}}, remaining())
                        break
                    except (RuntimeError, OSError, ValueError, HTTPException) as exc:
                        error = self.last_error or {}
                        if progress:
                            actual_requests.extend(self._take_carbon_attempts())
                        actual = error.get('gateway_model')
                        if actual:
                            actual_requests.append({
                                'request_id': error.get('request_id'), 'model': actual,
                                'provider': 'vertex', 'error_code': str(exc) if isinstance(exc, RuntimeError)
                                and str(exc).startswith('vertex_') else type(exc).__name__,
                            })
                        if (getattr(self, '_turn_model', None) and not attempt and remaining() >= 10
                                and str(exc) != 'vertex_turn_ownership_lost'):
                            # The lite lane never costs a reply: retry once on the normal model.
                            self._turn_model = None
                            self.last_error = None
                            continue
                        message = str(error.get('message', '')).lower()
                        if (not isinstance(exc, RuntimeError) or attempt or progress
                                or error.get('http_status') not in {429, 500, 502, 503, 504}
                                or 'budget' in message or 'daily_request_limit' in message
                                or time.monotonic() - request_started >= 60 or remaining() < 10
                                or not coordinator.check_token(claim['token'], 'gemini')):
                            raise
                        time.sleep(random.uniform(1, 2))
                        self.last_error = None
                if progress:
                    actual_requests.extend(self._take_carbon_attempts())
                selected_model = getattr(self, '_turn_model', None) or self.env.get('AGY_LLM_GATEWAY_MODELS')
                routed_model = value.get('_gateway_model')
                actual_model = (routed_model if routed_model and routed_model != selected_model
                                else value.get('modelVersion') or selected_model)
                actual_requests.append({'request_id': value.get('_gateway_request_id') or value.get('_provider_request_id'),
                                        'model': actual_model,
                                        'provider': value.get('_provider') or ('argon_backup' if getattr(self, '_using_backup', False) else 'vertex')})
                if value.get('_tool_protocol'):
                    actual_requests[-1]['tool_protocol'] = value['_tool_protocol']
                if value.get('_prefix_fingerprint'):
                    actual_requests[-1]['prefix'] = value['_prefix_fingerprint']
                for key in ('promptTokenCount', 'cachedContentTokenCount', 'candidatesTokenCount'):
                    count = (value.get('usageMetadata') or {}).get(key)
                    if type(count) is int and count >= 0:
                        actual_requests[-1][key] = count
                for key, count in value.get('usageMetadata', {}).items():
                    if type(count) is int and count >= 0:
                        usage[key] = usage.get(key, 0) + count
                        self.usage[key] = self.usage.get(key, 0) + count
                protocol_error = value.get('_carbon_error')
                if protocol_error:
                    actual_requests[-1]['error_code'] = protocol_error
                    if value.get('_finish_reason'):
                        actual_requests[-1]['finish_reason'] = value['_finish_reason']
                    tool = value.get('_invalid_tool', '')
                    issue = value.get('_argument_issue', '')
                    actual_requests[-1].update(tool=tool, argument_issue=issue)
                    if (getattr(self, '_carbon_repaired', False)
                            or progress and self._carbon_already_used_hydrogen(value)):
                        if progress and self._advance_carbon(protocol_error, value=value):
                            continue
                        raise RuntimeError(protocol_error)
                    self._carbon_repaired = True
                    self._carbon_correction = tool or '__text_only__'
                    # Preserve the valid roles in the conversation, without replaying rejected calls.
                    self.contents.append({'role': 'model', '_carbon_repair': True, 'parts': [{'text': '{}'}]})
                    self.contents.append({'role': 'user', '_carbon_repair': True, 'parts': [{'text':
                        '上一份工具协议回包未执行：' + ' '.join((protocol_error, tool, issue)) +
                        '。请按当前声明重新给出合法 calls 和 text；资料足够时可直接在 text 中作答。'}]})
                    continue
                self.note('running')
                if not coordinator.check_token(claim['token'], 'gemini'):
                    # A complete late reply restores normal waiting next turn;
                    # this turn remains owned by dsh, with no duplicate QQ send.
                    parts = (value.get('candidates') or [{}])[0].get('content', {}).get('parts', [])
                    ready = any(dispatched(part).get('functionCall', {}).get('name') in {'members.mention','reply.send','math.send','files.send','chat.export','diary.export','daily_report.send'}
                                or (part.get('text') and not part.get('thought')) for part in parts)
                    if ready:
                        from hakimi.models.provider_health import ProviderHealth
                        ProviderHealth(self.cwd, coordinator.clock).late_reply(claim['token'], claim['payload']['session_key'])
                    raise RuntimeError('vertex_turn_ownership_lost')
                candidates = value.get('candidates') or []
                if not candidates or not candidates[0].get('content', {}).get('parts'):
                    raise RuntimeError('vertex_empty_response')
                candidate = candidates[0]
                if candidate.get('finishReason') not in (None, 'STOP'):
                    self.last_error = {'finish_reason':candidate.get('finishReason')}
                    raise RuntimeError('vertex_incomplete_response')
                content = copy.deepcopy(candidate['content'])
                self.contents.append(content)  # Preserve every part and thought signature verbatim.
                candidate_texts = [part['text'] for part in content['parts'] if 'text' in part and not part.get('thought')]
                final_text = '\n'.join(candidate_texts)
                unconfirmed_claim = drawing_requested and claims_completed_drawing(final_text)
                if unconfirmed_claim:
                    final_text = ''
                else:
                    texts.extend(candidate_texts)
                responses = {}
                retrieval.begin(content['parts'])
                discoverable = available_names - retrieval.names if retrieval.exhausted else available_names
                parts = list(enumerate(content['parts']))
                if slim:
                    parts = [(index, dispatched(part)) for index, part in parts]
                if DRAW_TOOL in shown_names:
                    # A text reply consumes the only outbox slot for this turn.
                    last_draw = max((i for i, part in parts if part.get('functionCall', {}).get('name') == DRAW_TOOL),
                                    default=-1)
                    if last_draw >= 0:
                        before, deferred = [], []
                        for item in parts[:last_draw + 1]:
                            if item[1].get('functionCall', {}).get('name') == 'reply.send':
                                deferred.append(item)
                            else:
                                before.append(item)
                        parts = before + deferred + parts[last_draw + 1:]
                for index, part in parts:
                    call = part.get('functionCall')
                    if not call:
                        continue
                    if not coordinator.record_progress(claim['token']):
                        raise RuntimeError('vertex_turn_ownership_lost')
                    if not coordinator.tool_activity(claim['token'], call['name'], tool_remaining()):
                        raise RuntimeError('vertex_turn_ownership_lost')
                    call_args = dict(call.get('args', {}))
                    wire = part.get('_wire', call['name'])
                    tool_started = time.monotonic()
                    log_fields = {'lane': routing.get('lane'), 'model': actual_model}
                    try:
                        if slim and (call['name'] not in available_names or call['name'] == 'tools.call'):
                            output = {'error': 'unknown_tool', 'hint': '用tools.list查看可用工具名，再用tools.call调用。'}
                        elif call['name'] == DRAW_TOOL and DRAW_TOOL not in available_names:
                            output = {'error': 'drawing_not_requested'}
                        elif (drawing_requested and call['name'] == 'reply.send'
                              and claims_completed_drawing(call_args.get('text'))):
                            unconfirmed_claim = True
                            output = {'error': 'drawing_unconfirmed'}
                        elif review and call['name'] not in available_names:
                            output = {'error': 'review_tool_not_allowed'}
                        elif call['name'] == 'reply.send' and tool_diagnostic(call_args.get('text')):
                            output = {'error': 'internal_text_not_sent',
                                      'message': '这段是工具/系统说明，群友看不懂也不该看到；只发给群友的那句回复。'}
                        elif progress and call['name'] not in progress.delivery and (progress.calls >= 18 or progress.closing):
                            output = {'error': 'research_complete', 'message': '请用已取得的结果作答。'}
                        else:
                            if progress:
                                progress.touch()
                                progress.calls += 1
                            def execute(arguments):
                                if call['name'] == 'tools.list':
                                    return self.tool_runner(call['name'], arguments,
                                        dict(claim, _discoverable_tool_names=discoverable), tool_remaining())
                                self._tool_call_logged = True
                                try:
                                    return self.tool_runner(call['name'], arguments, claim, tool_remaining())
                                finally:
                                    self._tool_call_logged = False

                            def run_tool(arguments):
                                return self._run_carbon_tool(call['name'], arguments, execute) if progress else execute(arguments)

                            output = retrieval.run(call['name'], call_args, run_tool)
                            if progress:
                                progress.touch()
                    except subprocess.TimeoutExpired:
                        self._log_turn_tool(call['name'], 'timeout', claim, tool_started,
                                            error='model_tool_timeout', **log_fields)
                        raise TimeoutError('model_tool_timeout') from None
                    except BaseException as exc:
                        self._log_turn_tool(call['name'], 'timeout' if isinstance(exc, TimeoutError) else 'error',
                                            claim, tool_started, error=exc, **log_fields)
                        raise
                    finally:
                        coordinator.tool_activity(claim['token'])
                    # Out-of-band tool diagnostics go to the log only, never to the model.
                    diagnostics = output.pop('_diagnostics', None) if isinstance(output, dict) else None
                    ok = not output.get('error') and output.get('ok', True)
                    self._log_turn_tool(call['name'], 'ok' if ok else 'error', claim, tool_started,
                                        error=None if ok else output.get('error') or 'not_ok',
                                        output=output, diagnostics=diagnostics, **log_fields)
                    if slim and call['name'] == 'tools.list' and ok and call_args.get('tool_name'):
                        output = dict(output, call_with='tools.call')
                    response = {'name': wire, 'response': compact_tool_result(output)}
                    if 'id' in call:
                        response['id'] = call['id']
                    responses[index] = {'functionResponse': response}
                    if call['name'] == 'tools.list' and ok and not slim:
                        requested = call_args.get('tool_name')
                        # The model can only call declared tools, so this turn
                        # still grows; later turns start with the tool declared.
                        if (isinstance(requested, str) and requested in discoverable
                                and requested not in active_names):
                            active_names.add(requested)
                            remember_tools(claim['payload'], {requested}, self.cwd)
                    if (not ok and not review and not slim and self.last_error and self.last_error.get('tool') == call['name']
                            and 'runtime.status' not in active_names):
                        active_names.add('runtime.status')
                        remember_tools(claim['payload'], {'runtime.status'}, self.cwd)
                    if call['name'] == 'members.mention':
                        if ok and output.get('sent'):
                            submitted = True
                            break
                    elif call['name'] in {'voice.speak','voice.hum'}:
                        if ok:
                            submitted = True
                            break
                        from hakimi.voice.tts import failed_voice_reply
                        fallback = failed_voice_reply(output, call_args.get('text'))
                        if fallback:
                            from hakimi.chat.reply_format import text_bubbles
                            receipt = coordinator.submit_reply(claim['token'], text_bubbles(fallback), 'gemini')
                            if not receipt.get('accepted'):
                                raise RuntimeError('vertex_reply_submission_failed')
                            submitted = True
                            break
                    elif call['name'] == DRAW_TOOL:
                        if ok:
                            submitted = True
                            break
                        drawing_cooldown = drawing_cooldown or output.get('error') == 'drawing_cooldown'
                        drawing_uncertain = drawing_uncertain or output.get('error') == 'drawing_submission_unconfirmed'
                        from hakimi.tools.drawing_delivery import failure_text
                        fallback = failure_text(output)
                        if fallback:
                            from hakimi.chat.reply_format import text_bubbles
                            receipt = coordinator.submit_reply(claim['token'], text_bubbles(fallback), 'gemini')
                            if not receipt.get('accepted'):
                                raise RuntimeError('vertex_reply_submission_failed')
                            submitted = True
                            break
                    elif call['name'] in {'reply.send','math.send','files.send','chat.export','diary.export','daily_report.send'} and ok:
                        submitted = True
                    if call['name'] == 'reply.skip' and ok:
                        skipped = True
                        break
                    media = []
                    if call['name'] == 'image.read' and ok:
                        media = self._images(claim, [call.get('args', {}).get('path')])
                    if call['name'] in {'video.watch','video.watch_miniapp','video.watch_attachment'} and ok:
                        media = self._images(claim, output.get('image_paths', []))
                    if media:
                        # Gemini expects tool media inside its own functionResponse.
                        response['parts'] = [p for p in media if 'inlineData' in p]
                        notes = [p['text'] for p in media if 'text' in p]
                        paths = output.get('image_paths')
                        # The ordered paths already identify these inline images.
                        if ('image_notes' in output or not isinstance(paths, list)
                                or len(paths) != len(response['parts'])
                                or notes != [f'图片来源：{path}' for path in paths]):
                            response['response'] = dict(response['response'], image_notes=notes)
                response_parts = [responses[index] for index in sorted(responses)]
                if unconfirmed_claim and not (skipped or submitted):
                    fields = {'provider': 'gemini', 'trigger_id': claim.get('trigger_id', '')}
                    if (not drawing_repaired and not (drawing_cooldown or drawing_uncertain)
                            and DRAW_TOOL in (names | shown_names) and tool_remaining() > 2):
                        drawing_repaired = True
                        log_tool_call(self.cwd, DRAW_TOOL, 'reply_repair', **fields)
                        self.contents.append({'role': 'user', 'parts': [*response_parts, {'text': DRAWING_REPAIR_NOTE}]})
                        continue
                    log_tool_call(self.cwd, DRAW_TOOL, 'reply_unconfirmed', **fields)
                    response_parts = []
                    if not final_text and not drawing_uncertain:
                        final_text = DRAWING_UNCONFIRMED_REPLY
                if response_parts and not skipped and not submitted:
                    self.context_estimate += sum(
                        estimate_tokens(json.dumps(part['functionResponse']['response'],
                                                  ensure_ascii=False, separators=(',', ':')))
                        for part in response_parts)
                    if progress:
                        progress.rounds += 1
                    self.contents.append({'role': 'user', 'parts': response_parts})
                    continue
                if final_text and not submitted and not skipped and not review:
                    if not coordinator.record_progress(claim['token']):
                        raise RuntimeError('vertex_turn_ownership_lost')
                    if tool_diagnostic(final_text):
                        # A relay that broke the tool loop narrates it; let fallback answer instead.
                        self.last_error = {'code': 'vertex_tool_diagnostic_text'}
                        raise RuntimeError('vertex_tool_diagnostic_text')
                    receipt = self.tool_runner('reply.send', {'text': final_text}, claim, tool_remaining())
                    from hakimi.chat.mention_segments import UNRESOLVED, CLARIFY
                    if receipt.get('error') == UNRESOLVED:
                        cleared = coordinator.select_mention(claim['token'], 'gemini', None)
                        if cleared['accepted']:
                            final_text = CLARIFY
                            receipt = self.tool_runner('reply.send', {'text': final_text}, claim, tool_remaining())
                    if receipt.get('error') or not receipt.get('ok', True):
                        raise RuntimeError('vertex_reply_submission_failed')
                    submitted = True
                self.turns += 1
                self.context_estimate += estimate_tokens(''.join(texts))
                if review and not skipped:
                    if not coordinator.record_progress(claim['token']):
                        raise RuntimeError('vertex_turn_ownership_lost')
                    receipt = self.tool_runner('reply.skip', {}, claim, tool_remaining())
                    if receipt.get('error') or not receipt.get('ok', True):
                        raise RuntimeError('vertex_review_completion_failed')
                    skipped = True
                if not skipped and not coordinator.complete(claim['token']):
                    raise RuntimeError('vertex_turn_ownership_lost')
                self.note('ready')
                compatible = dict(input_tokens=usage.get('promptTokenCount',0),
                                  cached_input_tokens=usage.get('cachedContentTokenCount',0),
                                  output_tokens=usage.get('candidatesTokenCount',0) + usage.get('thoughtsTokenCount',0),
                                  total_tokens=usage.get('totalTokenCount',0), raw=usage)
                self.contents = []
                return dict(status='SUCCESS', response='\n'.join(texts), usage=compatible, reply_submitted=submitted,
                            conversation_id=self.conversation_id, num_turns=self.turns)
        except BaseException as exc:
            if isinstance(exc, Exception) and getattr(coordinator, 'was_superseded', lambda _: False)(claim.get('trigger_id')):
                self.last_error = None
                self.close('superseded')
                return dict(status='SUCCESS', response='', suppressed=True, usage={'raw':dict(usage)},
                            conversation_id=self.conversation_id, num_turns=self.turns)
            routing_error = exc
            if self.env.get('AGY_LLM_GATEWAY_MODELS') == 'gemini-4-carbon':
                from hakimi.models.carbon_diagnostics import failure
                exc.carbon_failure = failure(exc, self.last_error or {})
            if self.last_error is None:
                self.last_error = {'code':str(exc) if str(exc).startswith('vertex_') else type(exc).__name__}
            self.last_error['usage'] = dict(usage)
            exc.usage = dict(input_tokens=usage.get('promptTokenCount', 0),
                             output_tokens=usage.get('candidatesTokenCount', 0) + usage.get('thoughtsTokenCount', 0),
                             total_tokens=usage.get('totalTokenCount', 0), raw=dict(usage))
            self.close('error')
            raise
        finally:
            if progress:
                actual_requests.extend(self._take_carbon_attempts())
            if claim.get('task_model_routing'):
                from hakimi.models.task_routing import audit
                from hakimi.models.vertex_route import root_for
                audit(root_for(self.cwd), claim, claim['task_model_routing']['model'],
                      claim['task_model_routing']['reason'], actual_requests, routing_error)
