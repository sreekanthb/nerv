"""Read-only view of the project's files for the dashboard's Explorer tab.

Paths are relative to the project root, use ``/`` and must stay inside it after
symlinks are resolved. Version-control internals, nerv's runtime state, ``.env``
files and anything git ignores are never listed or served.
"""
import mimetypes
import os
import subprocess

HIDDEN = {'.git', '.hg', '.svn', 'node_modules', '__pycache__', '.venv', '.pytest_cache',
          '.mypy_cache', '.ruff_cache', '.DS_Store'}
HIDDEN_FOLDED = {name.casefold() for name in HIDDEN}
LIST_LIMIT = 2000
FILE_LIMIT = 25 * 1024 * 1024
TYPES = {'.md': 'text/markdown', '.markdown': 'text/markdown', '.mdx': 'text/markdown',
         '.toml': 'text/plain', '.yml': 'text/plain', '.yaml': 'text/plain', '.py': 'text/plain',
         '.ts': 'text/plain', '.tsx': 'text/plain', '.jsx': 'text/plain', '.sh': 'text/plain',
         '.lock': 'text/plain', '.cfg': 'text/plain', '.ini': 'text/plain', '.rs': 'text/plain',
         '.go': 'text/plain', '.svg': 'image/svg+xml', '.webp': 'image/webp'}


class NotAllowed(ValueError):
    pass


class TooLarge(ValueError):
    pass


def _private(parts):
    # Compare case-insensitively: macOS and Windows filesystems open `.GIT` as `.git`.
    parts = [p.casefold() for p in parts]
    return (any(p in HIDDEN_FOLDED or p == '.env' or p.startswith('.env.') for p in parts)
            or tuple(parts[:2]) == ('.nerv', 'state'))


def resolve(project, rel):
    """Return ``(absolute path, normalized relative path)`` or raise NotAllowed."""
    if not isinstance(rel, str) or '\0' in rel or '\\' in rel or len(rel) > 4096:
        raise NotAllowed(rel)
    parts = tuple(p for p in rel.split('/') if p not in ('', '.'))
    if '..' in parts or _private(parts):
        raise NotAllowed(rel)
    root = project.root.resolve()
    path = root.joinpath(*parts).resolve()
    if path != root and not path.is_relative_to(root):
        raise NotAllowed(rel)
    if _private(path.relative_to(root).parts):
        raise NotAllowed(rel)
    return path, '/'.join(parts)


def _ignored(project, paths):
    if not paths:
        return set()
    try:
        result = subprocess.run(['git', '-C', str(project.root), 'check-ignore', '-z', '--stdin'],
                                input='\0'.join(paths).encode(), capture_output=True, timeout=5)
    except subprocess.TimeoutExpired:
        # Unknown is not "not ignored": refuse rather than show a possibly private file.
        raise OSError('git check-ignore timed out') from None
    except (OSError, subprocess.SubprocessError):
        return set()  # git is not installed
    if result.returncode not in (0, 1):
        return set()  # not a git repository
    return {p.rstrip('/') for p in result.stdout.decode('utf-8', 'replace').split('\0') if p}


def list_dir(project, rel=''):
    path, rel = resolve(project, rel)
    if not path.is_dir():
        raise FileNotFoundError(rel)
    entries = []
    with os.scandir(path) as items:
        for item in items:
            child = f'{rel}/{item.name}' if rel else item.name
            try:
                resolve(project, child)
                is_dir = item.is_dir()
                if not is_dir and not item.is_file():
                    continue
                size = None if is_dir else item.stat().st_size
            except (NotAllowed, OSError):
                continue
            entries.append({'name': item.name, 'path': child, 'type': 'dir' if is_dir else 'file',
                            'size': size})
    ignored = _ignored(project, [e['path'] for e in entries])
    entries = [e for e in entries if e['path'] not in ignored]
    entries.sort(key=lambda e: (e['type'] != 'dir', e['name'].lower(), e['name']))
    return {'path': rel, 'entries': entries[:LIST_LIMIT], 'truncated': len(entries) > LIST_LIMIT}


def content_type(path):
    suffix = path.suffix.lower()
    kind = TYPES.get(suffix) or mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
    if kind.startswith('text/') or kind in ('application/json', 'application/javascript',
                                            'application/xml', 'image/svg+xml'):
        kind += '; charset=utf-8'
    return kind


def read_file(project, rel):
    path, rel = resolve(project, rel)
    # Check the symlink target too: a tracked link must not expose an ignored file.
    target = path.relative_to(project.root.resolve()).as_posix()
    if not path.is_file() or _ignored(project, sorted({rel, target})):
        raise FileNotFoundError(rel)
    if path.stat().st_size > FILE_LIMIT:
        raise TooLarge(rel)
    return path.read_bytes(), content_type(path)
