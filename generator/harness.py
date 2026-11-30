"""Clean Claude Code captures for the reference registry (no account, no tokens).

A capture runs `claude` with an empty HOME and a dummy token against context.FakeAPI, in a
deterministic fixture repo, and returns the first main-thread request. Experiments and the
generator vary one input at a time on top of these defaults.
"""
import json, os, shutil, subprocess, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
import context  # noqa: E402

FIXED_DATE = '2026-01-01T00:00:00+0000'
DEFAULT_FILES = {'README.md': '# demo\n\nA small fixture project.\n',
                 'CLAUDE.md': 'Project rules: use tabs for indentation.\n',
                 'src/app.py': 'print("hello")\n'}


def make_fixture(path, files=None, branch='main', user=('Fixture User', 'fixture@example.com'),
                 commits=('Initial commit',), dirty=None):
    """A git repo with fixed authors and dates, so its commit ids are the same on every machine."""
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path)
    env = dict(os.environ, GIT_AUTHOR_NAME=user[0], GIT_AUTHOR_EMAIL=user[1], GIT_COMMITTER_NAME=user[0],
               GIT_COMMITTER_EMAIL=user[1], GIT_AUTHOR_DATE=FIXED_DATE, GIT_COMMITTER_DATE=FIXED_DATE)
    g = lambda *a: subprocess.run(['git', '-C', path, *a], env=env, capture_output=True, check=True)
    g('init', '-q', '-b', branch)
    g('config', 'user.name', user[0]); g('config', 'user.email', user[1])
    for i, msg in enumerate(commits):
        for n, body in (files if files is not None else DEFAULT_FILES).items():
            p = os.path.join(path, n); os.makedirs(os.path.dirname(p), exist_ok=True)
            open(p, 'w').write(body if i == 0 else body + f'\n# rev {i}\n')
        g('add', '-A'); g('commit', '-q', '-m', msg)
    for n, body in (dirty or {}).items():
        open(os.path.join(path, n), 'w').write(body)
    return path


def clean_env(home, auth='oauth', shell='/bin/zsh', extra=None):
    env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': home, 'TERM': 'dumb', 'SHELL': shell,
           'LANG': 'C.UTF-8', 'DISABLE_AUTOUPDATER': '1'}
    if auth == 'oauth': env['CLAUDE_CODE_OAUTH_TOKEN'] = 'sk-ant-oat01-reference-dummy'
    else: env['ANTHROPIC_API_KEY'] = 'sk-ant-reference-dummy'
    env.update(extra or {})
    return env


def fresh_home(home, claude_json=None):
    shutil.rmtree(home, ignore_errors=True)
    os.makedirs(home)
    if claude_json is not None:
        json.dump(claude_json, open(os.path.join(home, '.claude.json'), 'w'))
    return home


def capture(repo, home, model='haiku', prompt='Reply ok.', auth='oauth', shell='/bin/zsh', env_extra=None,
            exe=None, args=(), claude_json=None):
    """Fresh HOME, then one `claude -p` against the fake API. Returns (main request or None, all requests)."""
    fresh_home(home, claude_json)
    if exe: os.environ['CCERT_CLAUDE_BIN'] = exe
    try:
        req, reqs, _ = context.capture(['-p', prompt, '--model', model, '--no-session-persistence', *args], repo,
                                       clean_env(home, auth, shell, env_extra))
    finally:
        if exe: os.environ.pop('CCERT_CLAUDE_BIN', None)
    return req, reqs


def canonical(req):
    return json.dumps(req, sort_keys=True, indent=1, ensure_ascii=False)


def texts(req):
    """Every text the request carries, as (where, line) pairs: system, messages, tools."""
    out = []
    for i, b in enumerate(context._blocks(req.get('system'))):
        out += [(f'system[{i}]', l) for l in b.get('text', '').splitlines()]
    for i, m in enumerate(req.get('messages', [])):
        for j, b in enumerate(context._blocks(m.get('content'))):
            t = b.get('text') if b.get('type') == 'text' else json.dumps(b, sort_keys=True, indent=1)
            out += [(f'{m.get("role")}[{i}].{j}', l) for l in (t or '').splitlines()]
    for t in req.get('tools', []):
        out += [(f'tool:{t.get("name")}', l) for l in context._tool_lines(t)]
    out += [(f'top:{k}', json.dumps(req[k], sort_keys=True)) for k in sorted(req)
            if k not in ('system', 'messages', 'tools')]
    return out


def diff(a, b):
    """Lines only in a, lines only in b (as (where, line)), order-insensitive within each location."""
    from collections import Counter
    ca, cb = Counter(texts(a)), Counter(texts(b))
    return sorted((ca - cb).elements()), sorted((cb - ca).elements())
