"""Read-only map of configured model profiles: account, provider label, models and uses.

    PYTHONPATH=src python -m bili_companion.runtime.profiles --config deploy/watcher.json [--json]

Each use is resolved by the same selection function the services call (routing,
profile loading and text-duty selection), so the table follows the code paths rather
than a hand-kept list. Accounts are shown only as ``acct-`` fingerprints; keys are
never printed. Nothing is written: no ledger, duty or state database is opened.
"""
import argparse
import json
from pathlib import Path
import re
import sys

from bili_companion.cognition.accounts import key_fingerprint, profile_account

# Words a config key may contain to describe a use; a key with none of them hides that use.
USE_NAME_HINTS = {
    'video-selection': {'selection'},
    'video-observe': {'video', 'observe', 'hydrogen'},
    'qq-summary': {'summary', 'feedback', 'notes'},
    'qq-summary-fallback': {'summary', 'feedback', 'notes'},
    'route-primary': {'primary', 'provider'},
    'claude-video': {'claude', 'video'},
    'live-relay': {'live', 'relay'},
    'text': {'text'},
    'qq-text': {'qq', 'text', 'hydrogen'},
    'review': {'review'},
    'review-haiku': {'review', 'haiku'},
    'review-sol': {'review', 'sol'},
    'review-sol-account-anchor': {'review', 'account', 'anchor'},
    'video-native-observe': {'native', 'vertex'},
    'vertex-fallback': {'vertex'},
}
MODEL_FAMILIES = ('claude', 'sonnet', 'haiku', 'sol', 'terra', 'hydrogen', 'flash')
TEXT_DUTY_KEYS = {'qq': 'qq_hydrogen_profile', 'review': 'qq_review_sonnet_profile',
                  'review_haiku': 'qq_review_haiku_profile'}


def _tokens(name):
    return set(re.split(r'[^a-z0-9]+', name.lower())) - {''}


def _code(exc):
    code = getattr(exc, 'code', None)
    return code if isinstance(code, str) and re.fullmatch('[A-Za-z0-9_]{1,80}', code) else type(exc).__name__


def _read_raw(path):
    try:
        raw = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return None
    return raw if isinstance(raw, dict) else None


class ProfileMap:
    def __init__(self, config):
        self.config = config
        self.rows = {}
        self.errors = []

    def key_path(self, key):
        if key == 'hydrogen_route.primary_profile':
            route = self.config.get('hydrogen_route')
            return route.get('primary_profile') if isinstance(route, dict) else None
        return self.config.get(key)

    def row(self, key):
        if key not in self.rows:
            path = self.key_path(key)
            row = dict(key=key, file=Path(path).name if isinstance(path, str) else path,
                       labels=[], host=None, models=[], account=None, uses=[], flags=[])
            raw = _read_raw(path) if isinstance(path, str) and path.endswith('.json') else None
            if raw is not None:
                row['account'], row['host'] = profile_account(raw)
                models = [raw.get('observer_model')] if raw.get('observer_model') else []
                models += [m for m in (raw.get('text_models') or {}).values() if isinstance(m, str)]
                row['models'] = list(dict.fromkeys(models))
            self.rows[key] = row
        return self.rows[key]

    def use(self, key, use, *, label=None, profile=None):
        row = self.row(key)
        if profile is not None:
            account, host = profile_account(profile)
            row['account'] = row['account'] or account
            row['host'] = row['host'] or host
        label = label or row['host']
        if label and label not in row['labels']:
            row['labels'].append(label)
        if use not in row['uses']:
            row['uses'].append(use)

    def attempt(self, use, resolve):
        try:
            resolve()
        except Exception as exc:  # A broken profile is reported, never fatal for the map.
            self.errors.append(dict(use=use, error=_code(exc)))

    def build(self):
        from bili_companion.cognition import routing
        from bili_companion.cognition.companion_text import text_profile
        from bili_companion.cognition.flash_duty import preferred_text_duty
        from bili_companion.cognition.profile import load_profile, load_review_sol_profile

        config = self.config

        # Watcher video duties (routing._build_video_routes).
        for purpose, key in routing.VIDEO_PROFILES.items():
            if config.get(key):
                def resolve(purpose=purpose, key=key):
                    profile = (routing.load_video_selection_profile(config) if purpose == 'video-selection'
                               else load_profile(config[key]))
                    self.use(key, purpose, profile=profile)
                self.attempt(purpose, resolve)

        # QQ observation routes, active when the ordered QQ observer is configured (qq_request.build).
        if 'qq_video_sol_profile' in config:
            for route, field, model, mode, channel in routing.QQ_MEDIA_ROUTES:
                def resolve(route=route, field=field, model=model, mode=mode, channel=channel):
                    profile = load_profile(config[field])
                    if profile.observer_model != model or profile.raw['media_mode'] != mode:
                        self.row(field)['flags'].append('route ' + route + ' expects ' + model + '/' + mode)
                    self.use(field, 'qq-observe:' + route, label=channel, profile=profile)
                self.attempt('qq-observe:' + route, resolve)

        # QQ closing summary and its second account (qq_request.build feedback factories).
        if config.get(routing.QQ_SUMMARY_PROFILE):
            self.attempt('qq-summary', lambda: self.use(
                routing.QQ_SUMMARY_PROFILE, 'qq-summary', profile=routing.qq_feedback_profile(config)))
            if routing.qq_feedback_fallback_ready(config):
                self.attempt('qq-summary-fallback', lambda: self.use(
                    routing.QQ_SUMMARY_FALLBACK_PROFILE, 'qq-summary-fallback',
                    profile=routing._qq_feedback_fallback_profile(config)))

        # Live/video primary route and its Sol / relay-Hydrogen observers (routing.build_route).
        route = config.get('hydrogen_route')
        if isinstance(route, dict):
            primary_key = 'hydrogen_route.primary_profile' if route.get('primary_profile') else 'provider_profile'
            primary = []

            def resolve_primary():
                profile = load_profile(self.key_path(primary_key), audit_costs=False)
                primary.append(profile)
                self.use(primary_key, 'route-primary', profile=profile)
            self.attempt('route-primary', resolve_primary)
            if primary:
                def resolve_observers():
                    settings = None
                    if 'text_provider_profile' in config or 'text_models' in primary[0].raw:
                        settings = text_profile(config) or primary[0].raw
                    sol = routing.claude_video_profile(config, settings, primary[0])
                    if sol is not None:
                        self.use('claude_video_profile', 'claude-video', profile=sol)
                        relay = routing.live_relay_profile(config, sol)
                        if relay is not None:
                            self.use('live_relay_hydrogen_profile', 'live-relay', profile=relay)
                self.attempt('claude-video', resolve_observers)
        elif config.get('provider_profile') and not config.get('vertex_model'):
            self.attempt('route-primary', lambda: self.use(
                'provider_profile', 'route-primary', profile=load_profile(config['provider_profile'], audit_costs=False)))

        # Claude-line text (companion_text.text_profile).
        if config.get('text_provider_profile'):
            self.attempt('text', lambda: self.use('text_provider_profile', 'text', profile=text_profile(config)))

        # QQ chat responder and post-turn reviewers (flash_duty.preferred_text_duty).
        lanes = ['qq', 'review'] + ([] if config.get('review_hydrogen_first') else ['review_haiku'])
        for lane in lanes:
            def resolve(lane=lane):
                selected = preferred_text_duty(config, lane)
                if selected is None:
                    return
                path = selected[0].split('#', 1)[0]
                keys = [key for key in TEXT_DUTY_KEYS.values() if config.get(key) == path]
                key = TEXT_DUTY_KEYS[lane] if TEXT_DUTY_KEYS[lane] in keys else keys[0]
                self.use(key, {'qq': 'qq-text', 'review': 'review', 'review_haiku': 'review-haiku'}[lane])
            self.attempt(lane, resolve)

        # Review Sol transport used by the app (profile.load_review_sol_profile) and its account anchor.
        def resolve_review_sol():
            profile = load_review_sol_profile(config, audit_costs=False)
            key = 'qq_review_sol_profile' if config.get('qq_review_sol_profile') else 'video_selection_profile'
            self.use(key, 'review-sol', profile=profile)
            anchor = next(key for key in ('qq_review_original_account_profile', 'qq_hydrogen_profile',
                                          'qq_flash_low_profile') if config.get(key))
            self.use(anchor, 'review-sol-account-anchor')
        if config.get('qq_review_sol_profile') or config.get('video_selection_profile'):
            self.attempt('review-sol', resolve_review_sol)

        # Vertex gateway routes (one gateway key).
        gateway = key_fingerprint(config.get('gateway_key_file'))
        for key, use in (('video_native_vertex_model', 'video-native-observe'), ('vertex_model', 'vertex-fallback')):
            if config.get(key):
                row = self.row(key)
                row.update(file=None, host='vertex-gateway', models=[config[key]], account=gateway)
                self.use(key, use, label='vertex')

        # Configured profiles that no code path above selects.
        for key in sorted(config):
            if key.endswith('_profile') and isinstance(config[key], str) and key not in self.rows:
                self.row(key)
        self.flag()
        return self

    def flag(self):
        for row in self.rows.values():
            names = _tokens(row['key'])
            if not row['uses']:
                twins = [key for key, other in self.rows.items() if other is not row and other['uses']
                         and other['file'] and self.key_path(key) == self.key_path(row['key'])]
                row['flags'].append('no companion routing use found'
                                    + (' (same file as ' + ', '.join(twins) + ')' if twins else ''))
            for use in row['uses']:
                hints = USE_NAME_HINTS.get(use) or _tokens(use.split(':', 1)[-1]) - {'qq'}
                if not names & hints:
                    row['flags'].append('name hides use ' + use)
            models = ' '.join(row['models']).lower()
            for family in MODEL_FAMILIES:
                if family in names and models and family not in models:
                    row['flags'].append('name says ' + family + ', model is ' + ','.join(row['models']))

    def accounts(self):
        grouped = {}
        for row in self.rows.values():
            if row['account']:
                entry = grouped.setdefault(row['account'], dict(hosts=[], keys=[]))
                if row['host'] and row['host'] not in entry['hosts']:
                    entry['hosts'].append(row['host'])
                entry['keys'].append(row['key'])
        return grouped

    def report(self):
        return dict(profiles=[self.rows[key] for key in sorted(self.rows)], accounts=self.accounts(),
                    errors=self.errors)


def render(report):
    columns = ('key', 'file', 'labels', 'host', 'models', 'account', 'uses', 'flags')
    lines = []
    cells = [[', '.join(row[c]) if isinstance(row[c], list) else (row[c] or '-') for c in columns]
             for row in report['profiles']]
    widths = [max([len(c)] + [len(r[i]) for r in cells if i < len(columns) - 1]) for i, c in enumerate(columns)]
    lines.append('  '.join(c.ljust(w) for c, w in zip(columns, widths)).rstrip())
    for row in cells:
        lines.append('  '.join(value.ljust(w) for value, w in zip(row, widths)).rstrip())
    lines.append('')
    lines.append('accounts:')
    for account, entry in sorted(report['accounts'].items()):
        lines.append(f"  {account}  {','.join(entry['hosts']) or '-'}  {', '.join(entry['keys'])}")
    for error in report['errors']:
        lines.append(f"unresolved use {error['use']}: {error['error']}")
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--config', default='deploy/watcher.json')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    config = json.loads(Path(args.config).read_text(encoding='utf-8'))
    report = ProfileMap(config).build().report()
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else render(report))
    return 0


if __name__ == '__main__':
    sys.exit(main())
