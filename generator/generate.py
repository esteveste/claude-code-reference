#!/usr/bin/env python3
"""Generate reference-registry entries: what a clean Claude Code sends, as a hash-only template.

  generate.py entry  --out DIR --auth oauth --shell zsh --model haiku --mode print [--plaintext]
  generate.py matrix --out DIR [--models opus,sonnet,haiku] [--plaintext]   (every key for this OS)
  generate.py index  DIR/<version>                                         (write index.json)

No account and no tokens: an empty HOME, a dummy token and a fake API (context.FakeAPI).
For every key and both variants (repo with / without a root CLAUDE.md) it captures:
  - fixture A and fixture B, which differ in every repo input (CLAUDE.md text, commits, branch,
    git user, path depth, prompt). After slot substitution both must give the *same* template,
    otherwise something we don't model depends on the input and the build fails;
  - fixture A a second time, which must give byte-identical output (determinism).
The entry stores only line hashes (no Claude Code text). --plaintext also writes the readable
template next to it, for local debugging only (never published).
"""
import argparse, hashlib, json, os, platform as pf, shutil, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE); sys.path.insert(0, os.path.dirname(HERE))
import context, harness as H  # noqa: E402

SCHEMA = 1
FIXTURES = {
    'A': dict(path='a/repo', files={**H.DEFAULT_FILES, 'CLAUDE.md': 'Project rules: use tabs for indentation.\n'},
              branch='main', user=('Fixture User', 'fixture@example.com'), commits=('Initial commit', 'Add app'),
              prompt='Reply ok.'),
    'B': dict(path='bb/some/deeper/repo', files={**H.DEFAULT_FILES,
                                                 'CLAUDE.md': 'Other rules.\n\nSecond paragraph, with `code`.\n\n\n'},
              branch='trunk', user=('Another Person', 'another@example.org'),
              commits=tuple(f'Change number {i}' for i in range(1, 8)), prompt='Please answer with one word.'),
}


def fixture(root, name, with_claude_md):
    f = FIXTURES[name]
    files = dict(f['files']) if with_claude_md else {k: v for k, v in f['files'].items() if k != 'CLAUDE.md'}
    repo = H.make_fixture(os.path.join(root, name + ('' if with_claude_md else '-none'), f['path']), files=files,
                          branch=f['branch'], user=f['user'], commits=f['commits'])
    return os.path.realpath(repo), f['prompt']


def capture(repo, home, mode, model, prompt, auth, shell, claude_json=None):
    """claude_json: extra ~/.claude.json content, e.g. a seeded flag cache (flags.py); None for entries."""
    # macOS: the system shells, as a default Mac has them (the Bash tool's text depends on the bash
    # version, and CI runners put Homebrew's bash 5 first in PATH).
    # Windows: the key itself (Git Bash is auto-detected; 'powershell-primary' turns the PowerShell tool on).
    sh = shell if os.name == 'nt' else f'/bin/{shell}' if sys.platform == 'darwin' else (shutil.which(shell) or f'/bin/{shell}')
    if mode == 'print':
        return H.capture(repo, home, model=model, prompt=prompt, auth=auth, shell=sh, claude_json=claude_json)[0]
    H.fresh_home(home)
    context.trusted_home(home, repo, api_key=context.DUMMY_APIKEY if auth == 'apikey' else None, extra=claude_json)
    return context.capture_interactive(repo, H.clean_env(home, auth, sh), prompt=prompt, model=model)[0]


def slotify(tpl, values):
    """Replace each slot's lines (computed by the verifier's own context.slot_values) with `<SLOT name>`."""
    out = dict(tpl, locations={})
    for where, ls in tpl['locations'].items():
        ls = list(ls)
        for name, vals in values.items():
            v = [context.norm(x, None) for x in vals]
            if not v: continue
            for i in range(len(ls) - len(v) + 1):
                if ls[i:i + len(v)] == v:
                    ls[i:i + len(v)] = [f'<SLOT {name}>']
                    break
        out['locations'][where] = ls
    return out


def claude_md_loaded(req, repo):
    blob = json.dumps(req, ensure_ascii=False)
    return any(json.dumps('Contents of ' + p, ensure_ascii=False)[1:-1] in blob
               for p in {repo + '/CLAUDE.md', os.path.join(repo, 'CLAUDE.md'), repo.replace('\\', '/') + '/CLAUDE.md'})


def build_variant(root, key, with_claude_md, log):
    tpls = {}
    for run, name in (('A1', 'A'), ('B', 'B'), ('A2', 'A')):
        repo, prompt = fixture(root, name, with_claude_md)
        req = capture(repo, os.path.join(root, 'home'), key['mode'], key['alias'], prompt, key['auth'], key['shell'])
        if not req:
            raise SystemExit(f'{run}: no main-thread request captured')
        if with_claude_md and not claude_md_loaded(req, repo):
            raise SystemExit(f'{run}: the fixture CLAUDE.md was not loaded (fixture under Claude Code\'s temp dir?)')
        got = context.shell_key(json.dumps(req))
        if got != key['shell']:  # the key must describe what Claude Code actually sent, not what we asked for
            raise SystemExit(f'{run}: asked for shell {key["shell"]}, the request says {got}')
        key['model'] = req.get('model')
        values = context.slot_values(repo, 'HEAD', [prompt])
        tpls[run] = slotify(context.template(req, repo), values)
    canon = {k: json.dumps(v, sort_keys=True, ensure_ascii=False) for k, v in tpls.items()}
    if canon['A1'] != canon['A2']:
        dump_diff(tpls['A1'], tpls['A2'], log, 'A run 1 vs A run 2'); raise SystemExit('not deterministic (see log)')
    if canon['A1'] != canon['B']:
        dump_diff(tpls['A1'], tpls['B'], log, 'fixture A vs B'); raise SystemExit('an input we do not model changes the request (see log)')
    return tpls['A1']


def dump_diff(a, b, log, label):
    import difflib
    with open(log, 'a') as f:
        f.write(f'== {label}\n')
        for w in sorted(set(a['locations']) | set(b['locations'])):
            for l in difflib.unified_diff(a['locations'].get(w, []), b['locations'].get(w, []), w, w, lineterm='', n=1):
                f.write(l + '\n')
        for n in sorted(set(a['tools']) | set(b['tools'])):
            if a['tools'].get(n) != b['tools'].get(n): f.write(f'tool {n} differs\n')


def binary_info(exe):
    real = os.path.realpath(exe)
    return {'path_kind': 'npm' if 'node_modules' in real else 'native', 'sha256': hashlib.sha256(open(real, 'rb').read()).hexdigest()}


def entry_name(key):
    return f'{key["platform"]}-{key["auth"]}-{key["shell"]}-{key["alias"]}-{key["mode"]}.json'


def cmd_entry(a, key=None):
    exe = context.claude_exe()
    ver = context.installed_version(exe)
    if a.version and a.version != ver:
        raise SystemExit(f'want Claude Code {a.version}, found {ver}')
    key = key or {'claude_code': ver, 'platform': sys.platform, 'auth': a.auth, 'shell': a.shell, 'alias': a.model,
                  'mode': a.mode}
    root = os.path.realpath(tempfile.mkdtemp(prefix='ccreg-gen-'))  # not under Claude Code's own temp dir
    log = os.path.join(a.out, '_logs', entry_name(key) + '.log')
    os.makedirs(os.path.dirname(log), exist_ok=True)
    variants = {}
    try:
        for name, with_md in (('claude_md', True), ('none', False)):
            variants[name] = build_variant(root, key, with_md, log)
    finally:
        H.rmtree(root)
    meta = {'schema': SCHEMA, 'key': key,
            'source': {'npm': f'@anthropic-ai/claude-code@{ver}', 'binary': binary_info(exe),
                       'npm_integrity': os.environ.get('CCREG_NPM_INTEGRITY'),
                       'os': f'{pf.system()} {pf.release()}', 'generator': os.environ.get('CCREG_GENERATOR', 'local')},
            'slots': {'claude_md': 'lines of CLAUDE.md at the base commit',
                      'recent_commits': '`git log -n 5 --format="%h %s"` at the base commit',
                      'prompt': "the session's first prompt (shown to reviewers separately)"}}
    entry = dict(meta, variants={n: strip(context.hash_template(t)) for n, t in variants.items()})
    vdir = os.path.join(a.out, ver)
    os.makedirs(vdir, exist_ok=True)
    path = os.path.join(vdir, entry_name(key))
    write_json(path, entry)
    if a.plaintext:
        pdir = os.path.join(a.out, '_plaintext', ver); os.makedirs(pdir, exist_ok=True)
        write_json(os.path.join(pdir, entry_name(key)), dict(meta, variants={n: strip(t) for n, t in variants.items()}))
    print(f'ok {path} (model {key["model"]})')
    return path


def strip(tpl):
    return {'hashed': tpl['hashed'], 'locations': tpl['locations'], 'tools': tpl['tools']}


def write_json(path, obj):
    with open(path, 'w') as f:
        json.dump(obj, f, sort_keys=True, indent=1, ensure_ascii=False); f.write('\n')


def _entry_job(a, key):
    """One matrix key, in its own process (own temp dirs, HOME and fake API port)."""
    try:
        cmd_entry(a, key); return entry_name(key), None
    except (SystemExit, Exception) as e:  # record it and go on, so one run shows every failure
        import traceback; traceback.print_exc()
        return entry_name(key), str(e) or type(e).__name__


def cmd_matrix(a):
    from concurrent.futures import ProcessPoolExecutor
    ver = context.installed_version()
    keys = []
    for mode in a.modes.split(','):
        for auth in a.auths.split(','):
            for shell in a.shells.split(','):
                if os.name != 'nt' and not shutil.which(shell): print(f'skip {shell}: not installed'); continue
                for model in a.models.split(','):
                    keys.append({'claude_code': ver, 'platform': sys.platform, 'auth': auth, 'shell': shell,
                                 'alias': model, 'mode': mode})
    # Keys are independent, so they run in parallel; the result doesn't depend on the order.
    with ProcessPoolExecutor(max_workers=max(1, a.jobs)) as ex:
        results = list(ex.map(_entry_job, [a] * len(keys), keys))
    failed = [(n, e) for n, e in results if e]
    for n, e in failed: print('FAILED', n, e, flush=True)
    if not a.no_index: write_index(os.path.join(a.out, ver))
    if failed: raise SystemExit(f'{len(failed)} entries failed')


def write_index(vdir):
    entries = {}
    for n in sorted(os.listdir(vdir)):
        if n.endswith('.json') and n != 'index.json':
            b = open(os.path.join(vdir, n), 'rb').read()
            entries[n] = {'sha256': hashlib.sha256(b).hexdigest(), 'key': json.loads(b)['key']}
    idx = {'schema': SCHEMA, 'entries': entries}
    fdir = os.path.join(vdir, 'flags')  # flag fragments per entry (flags.py catalogue), signed with the index
    if os.path.isdir(fdir):
        idx['flags'] = {n: {'sha256': hashlib.sha256(open(os.path.join(fdir, n), 'rb').read()).hexdigest()}
                        for n in sorted(os.listdir(fdir)) if n in entries}
    write_json(os.path.join(vdir, 'index.json'), idx)
    print(f'index: {len(entries)} entries, {len(idx.get("flags", {}))} flag catalogues in {vdir}')


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    e = sub.add_parser('entry'); e.add_argument('--out', required=True); e.add_argument('--version')
    e.add_argument('--auth', default='oauth', choices=['oauth', 'apikey'])
    e.add_argument('--shell', default='zsh'); e.add_argument('--model', default='haiku')
    e.add_argument('--mode', default='print', choices=['print', 'interactive']); e.add_argument('--plaintext', action='store_true')
    m = sub.add_parser('matrix'); m.add_argument('--out', required=True); m.add_argument('--version')
    m.add_argument('--models', default='opus,sonnet,haiku'); m.add_argument('--plaintext', action='store_true')
    m.add_argument('--modes', default='print,interactive'); m.add_argument('--auths', default='oauth,apikey')
    m.add_argument('--shells', default='bash,powershell-primary' if os.name == 'nt' else 'bash,zsh')
    m.add_argument('--no-index', action='store_true')
    m.add_argument('--jobs', type=int, default=min(4, os.cpu_count() or 1), help='keys built in parallel')
    i = sub.add_parser('index'); i.add_argument('vdir')
    a = ap.parse_args()
    if a.cmd == 'entry': cmd_entry(a)
    elif a.cmd == 'matrix': cmd_matrix(a)
    else: write_index(a.vdir)


if __name__ == '__main__':
    main()
