"""Project discovery, configuration and small shared filesystem helpers.

A nerv project is any directory containing ``.nerv/nerv.toml``. Everything nerv
writes at runtime lives under ``.nerv/state/``, which is never committed.
"""
from contextlib import contextmanager
from dataclasses import dataclass, field
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib

NERV_DIR = '.nerv'
CONFIG_NAME = 'nerv.toml'
RUNTIMES = ('codex', 'claude', 'opencode')
# Routing words that can never be member identities.
RESERVED = frozenset({'user', 'all', 'team', 'any', 'nerv', 'none', 'everyone'})
MEMBER_ID = re.compile(r'[a-z][a-z0-9-]{0,31}\Z')
DELIVERY_DEFAULTS = {'max_attempts': 2, 'receipt_timeout': 60.0, 'base_backoff': 5.0,
                     'poll_interval': 1.0, 'ack_delay': 300.0, 'note_delay': 120.0}


class ConfigError(ValueError):
    """The project configuration is missing or invalid."""


class LockBusy(ValueError):
    """Another cooperating process holds a named lock."""


@dataclass(frozen=True)
class Member:
    id: str
    name: str
    runtime: str
    role: str | None = None
    args: tuple = ()
    env: dict = field(default_factory=dict)
    codex_home: str | None = None
    cwd: str | None = None

    def role_path(self, project):
        return project.nerv_dir / self.role if self.role else None

    def workdir(self, project):
        """Where this member's session runs: ``cwd`` (relative to the project root,
        or absolute), else the project root."""
        if not self.cwd:
            return project.root
        return (project.root / Path(self.cwd).expanduser()).resolve()


@dataclass
class Project:
    root: Path
    name: str
    members: dict
    steward: str | None
    delivery: dict
    groups: dict = field(default_factory=dict)

    @property
    def nerv_dir(self):
        return self.root / NERV_DIR

    @property
    def state_dir(self):
        return self.nerv_dir / 'state'

    @property
    def runtime_dir(self):
        return self.state_dir / 'runtime'

    @property
    def db_path(self):
        return self.state_dir / 'nerv.db'

    @property
    def sessions_path(self):
        return self.state_dir / 'sessions.json'

    def member(self, value):
        """Return the configured member for an identity, or raise ValueError."""
        identity = normalize(value)
        if identity not in self.members:
            raise ValueError(f'Unknown member: {value!r}')
        return self.members[identity]

    def identity(self, value):
        return self.member(value).id

    def recipients(self, value, sender=None, *, allow_user=True):
        """Expand a comma list (members, groups, 'all', 'user') into sorted identities."""
        parts = value.split(',') if isinstance(value, str) else list(value or ())
        result = set()
        for part in parts:
            name = normalize(part)
            if not name:
                continue
            if name in ('all', 'team', 'everyone'):
                result.update(self.members)
            elif name in self.groups:
                result.update(self.groups[name])
            elif name == 'user' and allow_user:
                result.add('user')
            else:
                result.add(self.identity(name))
        result.discard(sender)
        if not result:
            raise ValueError('Choose at least one recipient other than the sender')
        return sorted(result)

    def bindings(self):
        data = read_json(self.sessions_path, {})
        if not isinstance(data, dict):
            raise ConfigError('Invalid session registry ' + str(self.sessions_path))
        return {member: binding for member, binding in data.items()
                if member in self.members and isinstance(binding, dict)}

    def save_binding(self, member, binding):
        with lock(self, 'sessions', wait=5):
            data = read_json(self.sessions_path, {})
            if binding is None:
                data.pop(member, None)
            else:
                data[member] = binding
            atomic_json(self.sessions_path, data)

    def session_name(self):
        """Stable tmux session name for this project directory."""
        import hashlib
        digest = hashlib.sha256(str(self.root).encode()).hexdigest()[:6]
        slug = re.sub(r'[^a-z0-9-]', '-', self.name.lower()).strip('-')[:24] or 'project'
        return f'nerv-{slug}-{digest}'


def normalize(value):
    return value.strip().lower() if isinstance(value, str) else ''


def find_root(start=None, explicit=None):
    """Locate the project: --root, then $NERV_ROOT, then the cwd and its parents.

    A git worktree outside the project tree also finds the main checkout's
    project, so agents working in their own worktree still reach the board.
    """
    for candidate in (explicit, os.environ.get('NERV_ROOT')):
        if candidate:
            path = Path(candidate).expanduser().resolve()
            if not (path / NERV_DIR / CONFIG_NAME).is_file():
                raise ConfigError(f'No {NERV_DIR}/{CONFIG_NAME} in {path}')
            return path
    start = Path(start or os.getcwd()).resolve()
    for path in (start, *start.parents):
        if (path / NERV_DIR / CONFIG_NAME).is_file():
            return path
    try:
        common = subprocess.run(['git', '-C', str(start), 'rev-parse', '--path-format=absolute',
                                 '--git-common-dir'], capture_output=True, text=True, timeout=3)
        if common.returncode == 0:
            main = Path(common.stdout.strip()).parent
            for path in (main, *main.parents):
                if (path / NERV_DIR / CONFIG_NAME).is_file():
                    return path
    except (OSError, subprocess.SubprocessError):
        pass
    raise ConfigError(f'Not inside a nerv project (no {NERV_DIR}/{CONFIG_NAME} found). '
                      'Run `nerv init` first.')


def parse_config(root, data):
    if not isinstance(data, dict):
        raise ConfigError('nerv.toml must be a table')
    project = data.get('project', {})
    if not isinstance(project, dict):
        raise ConfigError('[project] must be a table')
    name = project.get('name') or root.name
    if not isinstance(name, str):
        raise ConfigError('project.name must be a string')
    raw_members = data.get('members', {})
    if not isinstance(raw_members, dict):
        raise ConfigError('[members.<id>] entries must be tables')
    members = {}
    for ident, spec in raw_members.items():
        if not MEMBER_ID.fullmatch(ident) or ident in RESERVED:
            raise ConfigError(f'Invalid member id {ident!r}: use lowercase letters, digits and '
                              'dashes; user/all/team/any are reserved')
        if not isinstance(spec, dict):
            raise ConfigError(f'[members.{ident}] must be a table')
        unknown = set(spec) - {'name', 'runtime', 'role', 'args', 'env', 'codex_home', 'cwd'}
        if unknown:
            raise ConfigError(f'[members.{ident}] has unknown keys: {", ".join(sorted(unknown))}')
        runtime = spec.get('runtime')
        if runtime not in RUNTIMES:
            raise ConfigError(f'[members.{ident}] runtime must be one of {", ".join(RUNTIMES)}')
        args = spec.get('args', [])
        env = spec.get('env', {})
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            raise ConfigError(f'[members.{ident}] args must be a list of strings')
        if not isinstance(env, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
            raise ConfigError(f'[members.{ident}] env must map strings to strings')
        for key in ('name', 'role', 'codex_home', 'cwd'):
            if key in spec and not isinstance(spec[key], str):
                raise ConfigError(f'[members.{ident}] {key} must be a string')
        if spec.get('codex_home') and runtime != 'codex':
            raise ConfigError(f'[members.{ident}] codex_home only applies to codex members')
        members[ident] = Member(id=ident, name=spec.get('name') or ident.replace('-', ' ').title(),
                                runtime=runtime, role=spec.get('role'), args=tuple(args),
                                env=dict(env), codex_home=spec.get('codex_home'),
                                cwd=spec.get('cwd') or None)
    steward = project.get('steward')
    if steward is not None and steward not in members:
        raise ConfigError('project.steward must name a configured member')
    delivery = dict(DELIVERY_DEFAULTS)
    configured = data.get('delivery', {})
    if not isinstance(configured, dict) or set(configured) - set(DELIVERY_DEFAULTS):
        raise ConfigError('[delivery] supports: ' + ', '.join(DELIVERY_DEFAULTS))
    for key, value in configured.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ConfigError(f'delivery.{key} must be a positive number')
        delivery[key] = int(value) if key == 'max_attempts' else float(value)
    groups = {}
    raw_groups = data.get('groups', {})
    if not isinstance(raw_groups, dict):
        raise ConfigError('[groups] must map names to member lists')
    for group, names in raw_groups.items():
        if not MEMBER_ID.fullmatch(group) or group in RESERVED or group in members:
            raise ConfigError(f'Invalid group name {group!r}: use lowercase letters, digits and '
                              'dashes, not a member id or a reserved word')
        if (not isinstance(names, list) or not names
                or not all(isinstance(n, str) and n in members for n in names)):
            raise ConfigError(f'groups.{group} must be a non-empty list of member ids')
        groups[group] = sorted(set(names))
    return Project(root=root, name=name, members=members, steward=steward, delivery=delivery,
                   groups=groups)


def load(root=None, *, start=None):
    root = find_root(start, root)
    path = root / NERV_DIR / CONFIG_NAME
    try:
        data = tomllib.loads(path.read_text(encoding='utf-8'))
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f'{path}: {error}') from None
    return parse_config(root, data)


def nerv_command():
    """How agents should invoke nerv: the installed script, or this interpreter."""
    override = os.environ.get('NERV_COMMAND')
    if override:
        return override
    return 'nerv' if shutil.which('nerv') else shlex.join([sys.executable, '-m', 'nerv'])


def atomic_json(path, value, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name + '.')
    try:
        with os.fdopen(fd, 'w') as handle:
            json.dump(value, handle, indent=2, sort_keys=True)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


def tail_records(path, size=512 * 1024):
    """JSON objects from the last ``size`` bytes of a JSON-lines file, oldest first.

    Session logs grow to many megabytes; the newest records are all nerv needs."""
    records = []
    with open(path, 'rb') as handle:
        length = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, length - size))
        if length > size:
            handle.readline()  # drop the partial first line
        for line in handle:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                records.append(record)
    return records


@contextmanager
def lock(project, name, wait=0):
    """Exclusive advisory lock under state/runtime; raises LockBusy if not acquired."""
    if not re.fullmatch(r'[A-Za-z0-9._-]{1,80}', name):
        raise ValueError('Invalid lock name')
    directory = project.runtime_dir
    directory.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait
    with (directory / (name + '.lock')).open('a') as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockBusy('Another process holds the ' + name + ' lock') from None
                time.sleep(0.02)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def lock_held(project, name):
    path = project.runtime_dir / (name + '.lock')
    try:
        with path.open('r') as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle, fcntl.LOCK_UN)
    except FileNotFoundError:
        pass
    return False
