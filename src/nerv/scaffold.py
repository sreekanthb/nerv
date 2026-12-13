"""``nerv init``: create .nerv/ in a project without touching anything else
except a small, clearly delimited block in AGENTS.md (and CLAUDE.md)."""
from importlib import resources
import json
from pathlib import Path
import re

from nerv import project as projects, store
from nerv.project import CONFIG_NAME, MEMBER_ID, NERV_DIR, RESERVED, RUNTIMES

DEFAULT_TEAM = (('lead', 'claude'), ('builder', 'codex'), ('reviewer', 'codex'))
BLOCK_BEGIN, BLOCK_END = '<!-- nerv:begin -->', '<!-- nerv:end -->'
AGENTS_BLOCK = f'''{BLOCK_BEGIN}
## Agent team (nerv)

This project is worked on by a team of coding agents coordinated with
[nerv](https://github.com/sreekanthb/nerv). If your session was started by nerv
(you were told your nerv member id), follow `.nerv/PROTOCOL.md` and your role
file in `.nerv/roles/`. Otherwise you can ignore this section.
{BLOCK_END}
'''


def _template(name):
    return resources.files('nerv').joinpath('templates', name).read_text(encoding='utf-8')


def _q(value):
    """A TOML basic string (JSON escaping is a valid subset)."""
    return json.dumps(value, ensure_ascii=False)


def validate_id(ident, taken=()):
    ident = (ident or '').strip().lower()
    if not MEMBER_ID.fullmatch(ident) or ident in RESERVED:
        raise ValueError(f'Invalid member id {ident!r}: use lowercase letters, digits and dashes '
                         f'(not {", ".join(sorted(RESERVED))})')
    if ident in taken:
        raise ValueError('Duplicate member id ' + ident)
    return ident


def parse_members(values):
    """'lead=claude' entries -> [{'id', 'runtime'}], validated."""
    team = []
    for value in values or ():
        ident, sep, runtime = value.partition('=')
        runtime = runtime.strip().lower()
        if not sep or runtime not in RUNTIMES:
            raise ValueError(f'Use --member id=runtime with runtime in {", ".join(RUNTIMES)}: {value!r}')
        team.append({'id': validate_id(ident, [m['id'] for m in team]), 'runtime': runtime})
    return team or [{'id': i, 'runtime': r} for i, r in DEFAULT_TEAM]


def config_text(name, team, groups=None):
    """Render the chosen member settings and project groups as TOML."""
    lines = ['# nerv project configuration. Docs: https://github.com/sreekanthb/nerv', '',
             '[project]', f'name = {_q(name)}',
             '# steward = "lead"   # optional: the member allowed to archive tasks', '']
    for spec in team:
        ident, runtime = spec['id'], spec['runtime']
        lines += [f'[members.{ident}]', f'name = {_q(spec.get("name") or ident.replace("-", " ").title())}',
                  f'runtime = "{runtime}"', f'role = "roles/{ident}.md"']
        if runtime == 'codex':
            if spec.get('codex_home'):
                lines.append(f'codex_home = {_q(spec["codex_home"])}   # this member\'s Codex account')
            else:
                lines.append('# codex_home = "~/.codex-' + ident + '"   # separate Codex account or profile')
        if spec.get('cwd'):
            lines.append(f'cwd = {_q(spec["cwd"])}   # working directory')
        else:
            lines.append('# cwd = "../' + ident + '"   # working directory (a worktree, another repo); default: project root')
        if spec.get('args'):
            lines.append('args = [' + ', '.join(_q(arg) for arg in spec['args']) + ']')
        else:
            lines.append('# args = []   # extra CLI arguments, e.g. a model flag')
        if spec.get('env'):
            pairs = [f'{_q(key)} = {_q(value)}' for key, value in spec['env'].items()]
            lines.append('env = { ' + ', '.join(pairs) + ' }')
        lines.append('')
    if groups:
        lines += ['# Groups work like `all` for a subset: `nerv send --to <group> ...`,',
                  '# and each gets its own conversation in the dashboard.', '[groups]']
        lines += [f'{g} = [{", ".join(_q(m) for m in ms)}]' for g, ms in groups.items()]
        lines.append('')
    else:
        lines += ['# Named groups work like `all` for a subset: `nerv send --to product ...`,',
                  '# and each gets its own conversation in the dashboard.',
                  '# [groups]', '# product = [' + ', '.join(_q(m['id']) for m in team[:2]) + ']', '']
    lines += ['[delivery]', '# max_attempts = 2       # wake-ups per notification before giving up',
              '# receipt_timeout = 60    # seconds to wait for a read before re-waking', '']
    return '\n'.join(lines)


def _upsert_block(path, block):
    text = path.read_text(encoding='utf-8') if path.exists() else ''
    pattern = re.compile(re.escape(BLOCK_BEGIN) + r'.*?' + re.escape(BLOCK_END) + r'\n?', re.S)
    if pattern.search(text):
        updated = pattern.sub(lambda _: block, text)
    else:
        updated = text + ('\n' if text and not text.endswith('\n') else '') + ('\n' if text else '') + block
    if updated != text:
        path.write_text(updated, encoding='utf-8')
        return True
    return False


def init(root, *, name=None, members=None, team=None, groups=None):
    """Create .nerv/. ``members`` are 'id=runtime' strings; ``team`` is the richer
    form from the interactive setup ([{'id', 'runtime', 'codex_home', 'cwd', 'template'}])."""
    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError(f'{root} is not a directory')
    nerv_dir = root / NERV_DIR
    config = nerv_dir / CONFIG_NAME
    created = []
    team = team or parse_members(members)
    templates = {spec['id']: spec.get('template') for spec in team}
    if config.exists():
        if members or groups:
            raise ValueError(f'{config} already exists; edit it to change members')
    else:
        nerv_dir.mkdir(exist_ok=True)
        config.write_text(config_text(name or root.name, team, groups), encoding='utf-8')
        created.append(str(config.relative_to(root)))
    project = projects.load(root)
    for path, content in (
            (nerv_dir / '.gitignore', 'state/\n'),
            (nerv_dir / 'PROTOCOL.md', _template('PROTOCOL.md'))):
        if not path.exists():
            path.write_text(content, encoding='utf-8')
            created.append(str(path.relative_to(root)))
    for member in project.members.values():
        if not member.role:
            continue
        path = member.role_path(project)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            template = templates.get(member.id) or member.id
            try:
                content = _template(f'roles/{template}.md')
            except FileNotFoundError:
                content = _template('roles/member.md')
            content = content.replace('{name}', member.id)
            path.write_text(content, encoding='utf-8')
            created.append(str(path.relative_to(root)))
    if _upsert_block(root / 'AGENTS.md', AGENTS_BLOCK):
        created.append('AGENTS.md (nerv block)')
    claude_members = [m for m in project.members.values() if m.runtime == 'claude']
    if claude_members:
        claude_md = root / 'CLAUDE.md'
        if not claude_md.exists():
            claude_md.write_text('@AGENTS.md\n', encoding='utf-8')
            created.append('CLAUDE.md (imports AGENTS.md)')
        elif '@AGENTS.md' not in claude_md.read_text(encoding='utf-8'):
            if _upsert_block(claude_md, AGENTS_BLOCK):
                created.append('CLAUDE.md (nerv block)')
    result = store.initialize(project)
    if result['created']:
        created.append(str(project.db_path.relative_to(root)) + ' (board)')
    return project, created
