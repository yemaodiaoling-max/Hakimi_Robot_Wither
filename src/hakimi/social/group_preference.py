"""Resolve a group's preference question using trusted scores and visible turns."""
from hakimi.social.group_candidates import candidates
from hakimi.social.preference_intent import parse

_LABEL = {'affinity': '偏心', 'closeness': '最熟', 'chat': '最爱聊'}
_TIE = 3


def _question(row):
    return parse(row.get('text'), row.get('self_id'))


def _preceding(rows, target):
    """Only follow a short exchange with this speaker, never another member's question."""
    prior = None
    replies = []
    author = str(target.get('user_id'))
    for row in rows:
        if str(row.get('message_id')) == str(target.get('message_id')):
            break
        user = str(row.get('user_id'))
        if user == 'SELF':
            if prior:
                replies.append(str(row.get('text') or ''))
            continue
        if user != author:
            prior, replies = None, []
            continue
        then, now = row.get('received_at'), target.get('received_at')
        if isinstance(then, (float, int)) and isinstance(now, (float, int)) and not 0 <= now-then <= 120:
            continue
        question = _question(row)
        if question and question['followup']:
            if prior and question['exclude_owner']:
                prior = dict(prior, exclude_owner=True)
                replies = []
            continue
        prior, replies = question, []
    return prior, ' '.join(replies)


def _named_in(text, people):
    names = [person for person in people if person['name'] in text]
    return names[0] if len(names) == 1 else None


def _resolve(label, people, rows, target, previous):
    label = label.lstrip('@＠').strip()
    if label == '我':
        label = str(target.get('user_id'))
    elif label in ('他', '她', 'TA', 'ta'):
        quoted = target.get('reply_to')
        row = next((row for row in rows if quoted and str(row.get('message_id')) == str(quoted)), None)
        if row and str(row.get('user_id')) != 'SELF':
            label = str(row.get('user_id'))
        elif previous:
            return previous
        else:
            return None
    if label == '主人':
        matches = [p for p in people if p['owner']]
    else:
        field = 'id' if label.isdecimal() else 'name'
        matches = [p for p in people if p[field] == label]
    return matches[0] if len(matches) == 1 else None


def _score(person, metric):
    if metric == 'affinity':
        return person['affinity']
    familiarity = person['closeness']
    if familiarity is None or metric == 'closeness':
        return familiarity
    return (person['affinity'] * 3 + familiarity * 2) / 5


def preference(data, rows, target, base, now):
    """Return a feeling and at most two public names, never reply text or scores."""
    session = data.get('session_key', '')
    if (not isinstance(session, str) or not session.startswith('group:')
            or not target or str(target.get('user_id', '')) in ('', 'SELF')
            or data.get('is_proactive') or data.get('cold_topic_request')
            or isinstance(data.get('internal_review'), dict)):
        return None
    question = _question(target)
    if not question:
        return None
    prior, reply = _preceding(rows, target)
    if question['followup']:
        if not prior or prior['pair']:
            return None
        question = dict(question, metric=prior['metric'],
                        exclude_owner=prior['exclude_owner'] or question['exclude_owner'])
    metric = question['metric']
    people = candidates(base, session, rows, now)
    if question['exclude_owner']:
        people = [p for p in people if not p['owner']]
    previous = _named_in(reply, people) if prior else None
    if question['pair']:
        pair = [_resolve(name, people, rows, target, previous) for name in question['pair']]
        if not all(pair) or pair[0]['id'] == pair[1]['id']:
            return {'比较': '对象未确认'}
        people = pair
    scores = [(p, _score(p, metric)) for p in people]
    ranked = sorted(((p, s) for p, s in scores if s is not None), key=lambda item: -item[1])
    if len(ranked) < 2:
        return {'比较': '了解不足'}
    if question.get('self_followup'):
        me = next((s for p, s in ranked if p['id'] == str(target.get('user_id'))), None)
        if me is None:
            return {'提问者': '了解不足'}
        if metric == 'affinity' and ranked[0][1] <= 50:
            return {'偏心': '尚无明确人选'}
        if me < ranked[0][1] - _TIE:
            return {'提问者': {'affinity': '另有偏爱', 'closeness': '另有更熟的人',
                             'chat': '另有更聊得来的人'}[metric]}
        return {'提问者': '同样亲近' if ranked[0][1] - ranked[1][1] <= _TIE else _LABEL[metric]}
    key = _LABEL[metric]
    keep_previous = (previous and prior['metric'] == metric and not prior['pair']
                     and not question['pair'] and prior['rank'] == 1)
    if keep_previous:
        for index, (person, score) in enumerate(ranked):
            if person == previous and ranked[0][1] - score <= _TIE:
                ranked.insert(0, ranked.pop(index))
                break
    if question['rank'] == 2:
        ranked = ranked[1:]
        key = '其次'
    winner, best = ranked[0]
    if metric != 'closeness' and winner['affinity'] <= 50:
        return {'偏心': '尚无明确人选'}
    if len(ranked) > 1 and best - ranked[1][1] <= _TIE and not (keep_previous and winner == previous):
        return {'难分': [winner['name'], ranked[1][0]['name']]}
    return {key: winner['name']}
