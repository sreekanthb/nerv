"""``nerv init``: create .nerv/ in a project without touching anything else
except a small, clearly delimited block in AGENTS.md (and CLAUDE.md)."""
from importlib import resources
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


def parse_members(values):
    """'lead=claude' entries -> [(id, runtime)], validated."""
    team = []
    for value in values or ():
        ident, sep, runtime = value.partition('=')
        ident, runtime = ident.strip().lower(), runtime.strip().lower()
        if not sep or runtime not in RUNTIMES:
            raise ValueError(f'Use --member id=runtime with runtime in {", ".join(RUNTIMES)}: {value!r}')
        if not MEMBER_ID.fullmatch(ident) or ident in RESERVED:
            raise ValueError(f'Invalid member id {ident!r}')
        if ident in dict(team):
            raise ValueError('Duplicate member id ' + ident)
        team.append((ident, runtime))
    return team or list(DEFAULT_TEAM)


def config_text(name, team):
    lines = ['# nerv project configuration. Docs: https://github.com/sreekanthb/nerv', '',
             '[project]', f'name = "{name}"',
             '# steward = "lead"   # optional: the member allowed to archive tasks', '']
    for ident, runtime in team:
        lines += [f'[members.{ident}]', f'name = "{ident.replace("-", " ").title()}"',
                  f'runtime = "{runtime}"', f'role = "roles/{ident}.md"']
        if runtime == 'codex':
            lines.append('# codex_home = "~/.codex-' + ident + '"   # separate Codex account or profile')
        lines.append('# cwd = "../' + ident + '"   # working directory (a worktree, another repo); default: project root')
        lines.append('# args = []   # extra CLI arguments, e.g. a model flag')
        lines.append('')
    lines += ['# Named groups work like `all` for a subset: `nerv send --to product ...`,',
              '# and each gets its own conversation in the dashboard.',
              '# [groups]', '# product = ["' + '", "'.join(i for i, _ in team[:2]) + '"]', '',
              '[delivery]', '# max_attempts = 2       # wake-ups per notification before giving up',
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


def init(root, *, name=None, members=None):
    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError(f'{root} is not a directory')
    nerv_dir = root / NERV_DIR
    config = nerv_dir / CONFIG_NAME
    created = []
    team = parse_members(members)
    if config.exists():
        if members:
            raise ValueError(f'{config} already exists; edit it to change members')
    else:
        nerv_dir.mkdir(exist_ok=True)
        config.write_text(config_text(name or root.name, team), encoding='utf-8')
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
            try:
                content = _template(f'roles/{member.id}.md')
            except FileNotFoundError:
                content = _template('roles/member.md').replace('{name}', member.id)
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
