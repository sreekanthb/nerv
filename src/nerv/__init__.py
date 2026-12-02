"""nerv: run a team of coding agents on one project."""

__version__ = '0.2.0'


def build():
    """Which code is running: a commit, plus where it came from.

    * a local checkout (editable install): ``bd32fa9, ~/Dev/labs/nerv`` (+ ``modified``)
    * installed from git: ``bd32fa9, github.com/sreekanthb/nerv``
    * a normal release install: ``None``
    """
    import json
    from pathlib import Path
    import subprocess

    package = Path(__file__).resolve().parent
    try:
        top = subprocess.run(['git', '-C', str(package), 'rev-parse', '--show-toplevel'],
                             capture_output=True, text=True, timeout=3)
        if top.returncode == 0 and (Path(top.stdout.strip()) / 'src' / 'nerv') == package:
            root = Path(top.stdout.strip())
            commit = subprocess.run(['git', '-C', str(root), 'rev-parse', '--short', 'HEAD'],
                                    capture_output=True, text=True, timeout=3).stdout.strip()
            dirty = subprocess.run(['git', '-C', str(root), 'status', '--porcelain', '--', 'src'],
                                   capture_output=True, text=True, timeout=3).stdout.strip()
            home = Path.home()
            where = '~/' + str(root.relative_to(home)) if root.is_relative_to(home) else str(root)
            return f'{commit}, {where}' + (', modified' if dirty else '')
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        from importlib.metadata import distribution
        origin = json.loads(distribution('nerv-agents').read_text('direct_url.json') or '{}')
        commit = origin.get('vcs_info', {}).get('commit_id')
        if commit:
            url = origin.get('url', '').removeprefix('https://').removesuffix('.git')
            return f'{commit[:7]}, {url}'
    except (ImportError, OSError, ValueError, TypeError):
        pass
    return None


def version_text():
    detail = build()
    return f'nerv {__version__}' + (f' ({detail})' if detail else '')
