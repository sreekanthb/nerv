"""Interactive team selection and setup for ``nerv init``."""
from pathlib import Path
import shutil
import tomllib

from nerv.project import ConfigError, NERV_DIR, RUNTIMES, parse_config
from nerv.scaffold import validate_id

CLI = {'claude': 'claude', 'codex': 'codex', 'opencode': 'opencode'}
TEMPLATES = {'peer': 'equal engineer: architects, builds and reviews what it is assigned',
             'lead': 'plans and splits work, reviews and integrates',
             'builder': 'implements assigned tasks',
             'reviewer': 'reviews changes and tests',
             'blank': 'an empty role file you fill in'}


class Prompter:
    def __init__(self, ask=input, say=print):
        self.ask, self.say = ask, say

    def text(self, question, default=None, *, required=False):
        hint = f' [{default}]' if default else ''
        while True:
            try:
                answer = self.ask(f'{question}{hint}: ').strip()
            except EOFError:
                raise KeyboardInterrupt from None
            if answer:
                return answer
            if default is not None or not required:
                return default or ''
            self.say('  Please enter a value.')

    def choice(self, question, options, default):
        listing = '/'.join(f'[{o}]' if o == default else o for o in options)
        while True:
            answer = self.text(f'{question} ({listing})', None).lower() or default
            matches = [o for o in options if o == answer] or [o for o in options if o.startswith(answer)]
            if len(matches) == 1:
                return matches[0]
            self.say(f'  Choose one of: {", ".join(options)}.')

    def yes(self, question, default=True):
        answer = self.text(f'{question} ({"Y/n" if default else "y/N"})', None).lower()
        return default if not answer else answer in ('y', 'yes')


def installed():
    return [r for r in RUNTIMES if shutil.which(CLI[r])]


def _saved_members(path):
    try:
        with path.open('rb') as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        return []
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ConfigError(f'{path}: {error}') from None
    raw = data.get('members', {})
    if data.keys() - {'members'} or not isinstance(raw, dict):
        raise ConfigError(f'{path}: define saved members in [members.<id>] tables')
    team = []
    for ident, spec in raw.items():
        if not isinstance(spec, dict):
            raise ConfigError(f'{path}: [members.{ident}] must be a table')
        if 'role' in spec:
            raise ConfigError(f'{path}: use template to choose a starter role for {ident}')
        template = spec.pop('template', ident if ident in TEMPLATES else 'peer')
        if not isinstance(template, str) or template not in TEMPLATES:
            raise ConfigError(f'{path}: [members.{ident}] template must be one of {", ".join(TEMPLATES)}')
        team.append({**spec, 'id': ident, 'template': 'member' if template == 'blank' else template})
    try:
        parse_config(path.parent, data)
    except ConfigError as error:
        raise ConfigError(f'{path}: {error}') from None
    return team


def _pick_members(p, saved):
    numbers = {}
    for index, member in enumerate(saved, 1):
        ident = member['id']
        numbers[str(index)] = ident
        details = [member['runtime']]
        if member.get('codex_home'):
            details.append(member['codex_home'])
        p.say(f'  {index}. {ident} ({", ".join(details)})')
    while True:
        answer = p.text('Which members? Enter numbers or IDs separated by commas', 'all').lower()
        if answer == 'all':
            return saved
        tokens = [value.strip() for value in answer.split(',')]
        chosen = {numbers.get(token, token) for token in tokens}
        if chosen.issubset(numbers.values()):
            return [member for member in saved if member['id'] in chosen]
        p.say('  Choose a listed number or member ID for each entry, or enter all.')


def _manual_team(p, found):
    say = p.say
    team, codex_homes = [], []
    while True:
        number = len(team) + 1
        say(f'\nMember {number}')
        default_runtime = found[(number - 1) % len(found)] if found else 'codex'
        while True:
            try:
                ident = validate_id(p.text('  id (short name, e.g. ada, codex-a)', required=True),
                                    [m['id'] for m in team])
                break
            except ValueError as error:
                say('  ' + str(error))
        runtime = p.choice('  runtime', list(RUNTIMES), default_runtime)
        if runtime not in found:
            say(f'  Note: `{CLI[runtime]}` is not on PATH yet; install it before `nerv up`.')
        spec = {'id': ident, 'runtime': runtime}
        if runtime == 'codex':
            default_home = '~/.codex' if not codex_homes else f'~/.codex-{ident}'
            say('  Each Codex account lives in its own folder; a different folder means a '
                'different login (nerv up asks you to log in).')
            spec['codex_home'] = p.text('  Codex account folder', default_home)
            codex_homes.append(spec['codex_home'])
        cwd = p.text('  working directory (Enter = project root; or a worktree / other repo)', '')
        if cwd:
            spec['cwd'] = cwd
        default_template = ident if ident in TEMPLATES else 'peer'
        say('  Role templates: ' + '; '.join(f'{k}: {v}' for k, v in TEMPLATES.items()))
        template = p.choice('  role template', list(TEMPLATES), default_template)
        spec['template'] = 'member' if template == 'blank' else template
        team.append(spec)
        say(f'  Added {ident} ({runtime}).')
        if not p.yes('\nAdd another member?', default=len(team) < 2):
            break
    return team


def run(root, *, ask=input, say=print):
    """Ask for everything ``scaffold.init`` needs. Returns (name, team, groups)."""
    p = Prompter(ask, say)
    path = Path.home() / NERV_DIR / 'config.toml'
    saved = _saved_members(path)
    found = installed()
    say('Set up a nerv team. Press Enter to accept the [default]; Ctrl-C to cancel.')
    say('Agent CLIs found: ' + (', '.join(found) if found else 'none (install codex, claude or opencode)'))
    name = p.text('Project name', root.name)
    if saved:
        noun = 'member' if len(saved) == 1 else 'members'
        say(f'Found {len(saved)} saved {noun} in {path}.')
        team = _pick_members(p, saved)
    else:
        say(f'Found 0 saved members. Add [members.<id>] entries to {path} to reuse them.')
        team = _manual_team(p, found)
    groups = {}
    if len(team) > 2 and p.yes('Define groups (named subsets for messages and chat)?', default=False):
        ids = [m['id'] for m in team]
        while True:
            line = p.text('  group as name=member,member (Enter to finish)', '')
            if not line:
                break
            group, _, members = line.partition('=')
            try:
                group = validate_id(group, ids)
                chosen = [validate_id(m) for m in members.split(',') if m.strip()]
                unknown = [m for m in chosen if m not in ids]
                if unknown or not chosen:
                    raise ValueError('Unknown or missing members: ' + ', '.join(unknown or ['none']))
            except ValueError as error:
                say('  ' + str(error))
                continue
            groups[group] = chosen
    say('\nSummary')
    say(f'  project {name}')
    for spec in team:
        extra = [f"account {spec['codex_home']}"] if spec.get('codex_home') else []
        extra += [f"in {spec['cwd']}"] if spec.get('cwd') else []
        extra.append(f"role {spec['template'] if spec['template'] != 'member' else 'blank'}")
        say(f"  {spec['id']:<14} {spec['runtime']:<9} " + ', '.join(extra))
    for group, members in groups.items():
        say(f"  group {group}: {', '.join(members)}")
    if not p.yes('Create it?', default=True):
        raise KeyboardInterrupt
    return name, team, groups
