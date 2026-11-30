#!/usr/bin/env python3
"""Flag-fragment catalogue for registry entries (REGISTRY_PLAN §4.3 option 2, milestone M4).

  flags.py attribute --snapshots S1.json [S2.json …] --out flag_sets.json   [key options]   (private, local)
  flags.py catalogue --flag-sets flag_sets.json --out DIR/<version> [--entries DIR/<version>] [key options]

Account feature flags (GrowthBook, cached in ~/.claude.json) choose between texts built into Claude
Code. A registry entry is captured with no flags, so a real account's session differs from it in a
few places. This tool finds those places offline (a seeded flag cache, a dummy token, the fake API)
and records each one as a *fragment*: the exact span of the entry's template it replaces (by
position in the unfilled template) and the line hashes it puts there, labeled with the smallest set
of flags that makes Claude Code send it. The verifier accepts a span only if it equals a fragment at
that exact position, and always shows it, labeled by flag.

Two steps, so that what gets signed is reproducible without anyone's account:
  1. attribute (private): real flag snapshots -> the few minimal flag sets (names and values) that
     change the text. The snapshots never leave the machine; only flag_sets.json is published.
  2. catalogue (public, the registry's CI): each flag set alone -> its fragments, written to
     DIR/<version>/flags/<entry> and listed with a sha256 in the signed index (generate.py index).

Which flags are tried (no account needed, but snapshots help):
  - every boolean flag name seen in the snapshots, all set to true, and all set to false;
  - each snapshot as a whole (its real non-boolean values, e.g. strings and objects).
Every fragment seen in one of those configurations is attributed by group testing (halving the
configuration's flags), or by delta debugging when it needs several flags together. Then each
minimal flag set is captured alone, and everything it changes is recorded under its label.

Snapshots are private inputs. flag_sets.json holds only the flags that matter, with their values (review
it before publishing); a catalogue holds flag names, scalar values (objects as a sha256) and line hashes. --plaintext also writes the readable fragments next to it, for local debugging only.
"""
import argparse, hashlib, json, os, sys, tempfile, time
HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE); sys.path.insert(0, os.path.dirname(HERE))
import context, generate as G, harness as H  # noqa: E402

SCHEMA = 1


def flag_cache(flags):
    return {'cachedGrowthBookFeatures': flags, 'cachedFeatureFlags': flags}


def public_value(v):
    """What the catalogue publishes for a flag value: scalars as they are, objects as a digest."""
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return {'sha256': hashlib.sha256(json.dumps(v, sort_keys=True).encode()).hexdigest(), 'type': type(v).__name__}


class Prober:
    """Captures one key/variant with a given flag set and returns its fragments against the clean
    template, as a frozenset of hashable items:
      ('span', where, u1, u2, added_lines)   added_lines are normalized (plaintext) lines
      ('tool', name, whole_or_None)           whole = normalized JSON of the tool, None = removed
    Captures are cached by flag set."""

    def __init__(self, root, key, with_md):
        self.root, self.key = root, key
        self.repo, self.prompt = G.fixture(root, 'A', with_md)
        self.with_md = with_md
        self.home = os.path.join(root, 'home')
        self.values = context.slot_values(self.repo, 'HEAD', [self.prompt])
        self.cache, self.runs, self.secs = {}, 0, 0.0
        req = self._capture({})
        self.base = G.slotify(context.template(req, self.repo), self.values)
        self.filled = context.fill_slots(self.base, self.values)
        self.cache[frozenset()] = frozenset(self._frags(req))
        if self.cache[frozenset()]:
            raise SystemExit(f'the clean capture differs from its own template: {sorted(self.cache[frozenset()])[:3]}')

    def _capture(self, flags):
        t = time.time()
        cj = flag_cache(flags) if flags else None
        for attempt in range(3):
            req = G.capture(self.repo, self.home, self.key['mode'], self.key['alias'], self.prompt, self.key['auth'],
                            self.key['shell'], claude_json=cj)
            if req: break
        else:
            raise SystemExit(f'no main-thread request with {len(flags)} flags')
        self.runs += 1; self.secs += time.time() - t
        return req

    def _frags(self, req):
        out = []
        locs = context.locations(req)
        for where in sorted(set(locs) | set(self.filled['locations'])):
            ref = self.filled['locations'].get(where, [])
            got = [context.norm(l, self.repo) for l in locs.get(where, [])]
            for tag, i1, i2, j1, j2, at in context.spans(ref, got, self.filled['origin'].get(where),
                                                        self.filled['unfilled_len'].get(where)):
                out.append(('span', where, at[0], at[1], tuple(got[j1:j2])) if at else ('unplaced', where, tuple(got[j1:j2])))
        names = set()
        for t in req.get('tools', []):
            n = t.get('name'); names.add(n)
            whole = context.norm(json.dumps(t, sort_keys=True), self.repo)
            if n not in self.base['tools'] or self.base['tools'][n]['whole'] != whole:
                out.append(('tool', n, whole))
        out += [('tool', n, None) for n in self.base['tools'] if n not in names]
        return out

    def frags(self, flags):
        k = frozenset((n, json.dumps(v, sort_keys=True)) for n, v in flags.items())
        if k not in self.cache:
            self.cache[k] = frozenset(self._frags(self._capture(flags)))
        return self.cache[k]


def attribute(P, config, targets, found):
    """Group testing: find, for each target fragment (seen with the whole `config`), the smallest flag
    set within `config` that produces it. Adds {target: (flag names)} to `found`."""
    def sub(names): return {n: config[n] for n in names}

    def rec(names, tg):
        if not tg: return
        if len(names) == 1:
            for t in tg: found[t] = tuple(names)
            return
        a, b = names[:len(names) // 2], names[len(names) // 2:]
        fa, fb = P.frags(sub(a)), P.frags(sub(b))
        ta, tb = {t for t in tg if t in fa}, {t for t in tg if t in fb and t not in fa}
        rec(a, ta); rec(b, tb)
        for t in tg - ta - tb:  # needs flags from both halves together
            found[t] = ddmin(names, lambda ns: t in P.frags(sub(ns)))
    rec(sorted(config), set(targets))


def ddmin(names, test):
    """Delta debugging (Zeller): a 1-minimal subset of names for which test() still holds."""
    names, n = list(names), 2
    while len(names) >= 2:
        size = max(1, len(names) // n)
        chunks = [names[i:i + size] for i in range(0, len(names), size)]
        for c in chunks:
            rest = [x for x in names if x not in c]
            if rest and test(rest):
                names, n = rest, max(n - 1, 2); break
        else:
            if n >= len(names): break
            n = min(len(names), 2 * n)
    return tuple(names)


def configs(snapshots):
    bools = sorted({k for s in snapshots for k, v in s.items() if isinstance(v, bool)})
    out = [('all booleans true', {k: True for k in bools}), ('all booleans false', {k: False for k in bools})]
    out += [(f'snapshot {i + 1}', s) for i, s in enumerate(snapshots)]
    return out


def attribute_variant(root, key, with_md, snapshots, log):
    """Private step: the minimal flag sets (name -> value) that change what Claude Code sends."""
    P = Prober(root, key, with_md)
    found, label_values, unplaced = {}, {}, set()
    for name, cfg in configs(snapshots):
        fr = P.frags(cfg)
        unplaced |= {f for f in fr if f[0] == 'unplaced'}
        targets = {f for f in fr if f[0] != 'unplaced' and f not in found}
        log(f'  {name}: {len(fr)} fragment(s), {len(targets)} new; attributing')
        before = dict(found)
        attribute(P, cfg, targets, found)
        for t in found:
            if t not in before:
                label_values[t] = {n: cfg[n] for n in found[t]}
    sets = [json.loads(x) for x in sorted({json.dumps(v, sort_keys=True) for v in label_values.values()})]
    log(f'  {len(sets)} flag set(s) for {len(found)} fragment(s); {len(unplaced)} unplaceable; {P.runs} captures, {P.secs:.0f} s')
    return sets, len(unplaced)


def catalogue_variant(root, key, with_md, flag_sets, log):
    """Public step: capture each flag set alone and record everything it changes under its label.
    Needs only the flag sets (names and values), so the registry's CI can reproduce it."""
    P = Prober(root, key, with_md)
    frags, unplaced = {}, set()
    for flags in flag_sets:
        for f in P.frags(flags):
            if f[0] == 'unplaced': unplaced.add(f); continue
            frags.setdefault(f, flags)
    log(f'  {len(frags)} fragment(s) from {len(flag_sets)} flag set(s); {len(unplaced)} unplaceable; '
        f'{P.runs} captures, {P.secs:.0f} s')
    return frags, unplaced, P


def publish(frags, hashed=True):
    K = context.line_hash if hashed else (lambda x: x)
    spans, tools, values = [], [], {}
    for f, flags in sorted(frags.items(), key=lambda x: json.dumps(x[0][:4], default=str)):
        for n, v in flags.items(): values[n] = public_value(v)
        names = sorted(flags)
        if f[0] == 'span':
            spans.append({'where': f[1], 'at': [f[2], f[3]], 'add': [x if context.is_marker(x) else K(x) for x in f[4]],
                          'flags': {n: public_value(flags[n]) for n in names}})
        else:
            tools.append({'name': f[1], 'whole': None if f[2] is None else K(f[2]),
                          'flags': {n: public_value(flags[n]) for n in names}})
    return {'spans': spans, 'tools': tools}, values


def key_of(a):
    exe = context.claude_exe()
    return {'claude_code': context.installed_version(exe), 'platform': sys.platform, 'auth': a.auth, 'shell': a.shell,
            'alias': a.model, 'mode': a.mode}


def logger(out, name):
    os.makedirs(out, exist_ok=True)
    f = open(os.path.join(out, name + '.log'), 'a')
    def log(m):
        print(m, flush=True); f.write(m + '\n'); f.flush()
    return log


VARIANTS = (('claude_md', True), ('none', False))


def cmd_attribute(a):
    """snapshots (private) -> flag sets: only the flags that change the text, with their values."""
    key = key_of(a)
    snaps = []
    for p in a.snapshots:
        s = json.load(open(p)); snaps.append(s.get('cachedGrowthBookFeatures', s))
    name = G.entry_name(key)
    log = logger(os.path.dirname(os.path.abspath(a.out)), 'attribute-' + name)
    log(f'== attribute {name} ({len(snaps)} snapshot(s))')
    sets, unplaced = [], 0
    root = os.path.realpath(tempfile.mkdtemp(prefix='ccreg-flags-'))
    try:
        for vname, with_md in VARIANTS:
            log(f' variant {vname}')
            ss, u = attribute_variant(os.path.join(root, vname), key, with_md, snaps, log)
            sets += [x for x in ss if x not in sets]; unplaced += u
    finally:
        H.rmtree(root)
    G.write_json(a.out, {'schema': SCHEMA, 'claude_code': key['claude_code'], 'from_key': name,
                         'flag_sets': sorted(sets, key=lambda x: json.dumps(x, sort_keys=True)), 'unplaceable': unplaced})
    log(f'ok: {len(sets)} flag set(s) -> {a.out}')


def cmd_catalogue(a):
    """flag sets (public) -> fragments for one registry entry, positioned in that entry's template."""
    catalogue_key(key_of(a), json.load(open(a.flag_sets))['flag_sets'], a.out, a.entries, a.plaintext)


def catalogue_key(key, flag_sets, out_dir, entries=None, plaintext=False):
    name = G.entry_name(key)
    entry_sha = entry = None
    if entries:
        raw = open(os.path.join(entries, name), 'rb').read()
        entry_sha, entry = hashlib.sha256(raw).hexdigest(), json.loads(raw)
    log = logger(os.path.join(out_dir, '_logs'), 'flags-' + name)
    log(f'== catalogue {name} ({len(flag_sets)} flag set(s))')
    out = {'schema': SCHEMA, 'key': key, 'entry': name, 'entry_sha256': entry_sha, 'variants': {}, 'flags': {},
           'unplaceable': {}}
    plain = {}
    root = os.path.realpath(tempfile.mkdtemp(prefix='ccreg-flags-'))
    try:
        for vname, with_md in VARIANTS:
            log(f' variant {vname}')
            frags, unplaced, P = catalogue_variant(os.path.join(root, vname), key, with_md, flag_sets, log)
            if entry:  # positions are only meaningful in the published entry: it must be this template
                mine = G.strip(context.hash_template(P.base))
                if json.dumps(mine, sort_keys=True) != json.dumps(entry['variants'][vname], sort_keys=True):
                    raise SystemExit(f'{vname}: the clean capture is not the published entry {name}')
            out['variants'][vname], vals = publish(frags)
            out['flags'].update(vals)
            out['unplaceable'][vname] = len(unplaced)
            plain[vname] = publish(frags, hashed=False)[0]
    finally:
        H.rmtree(root)
    os.makedirs(os.path.join(out_dir, 'flags'), exist_ok=True)
    G.write_json(os.path.join(out_dir, 'flags', name), out)
    if plaintext:
        os.makedirs(os.path.join(out_dir, '_plaintext'), exist_ok=True)
        G.write_json(os.path.join(out_dir, '_plaintext', name), dict(out, variants=plain))
    log(f'ok {name}: ' + ', '.join(f'{v}: {len(x["spans"])} spans, {len(x["tools"])} tools' for v, x in out['variants'].items()))


def _matrix_job(key, flag_sets, vdir):
    try:
        catalogue_key(key, flag_sets, vdir, entries=vdir); return G.entry_name(key), None
    except (SystemExit, Exception) as e:
        import traceback; traceback.print_exc()
        return G.entry_name(key), str(e) or type(e).__name__


def pick_flag_sets(path, version):
    """--flag-sets may be a file, or a directory of <version>.json files: then this version's file, or
    the newest older one (flags change slowly; a stale set only means fewer fragments, which is safe:
    anything not recognised is shown as a finding). Returns (path or None, flag sets)."""
    if not os.path.isdir(path):
        return path, json.load(open(path))['flag_sets']
    v = lambda n: tuple(int(x) for x in n[:-5].split('.'))
    cands = sorted((n for n in os.listdir(path) if n.endswith('.json') and v(n) <= v(version + '.json')), key=v)
    if not cands:
        return None, []
    return os.path.join(path, cands[-1]), json.load(open(os.path.join(path, cands[-1])))['flag_sets']


def cmd_matrix(a):
    """A catalogue for every entry already built in DIR/<version> on this machine (the registry CI runs
    it right after `generate.py matrix`, in the same job, so each entry's base template is checked)."""
    from concurrent.futures import ProcessPoolExecutor
    version = os.path.basename(os.path.normpath(a.vdir))
    src, flag_sets = pick_flag_sets(a.flag_sets, version)
    if not flag_sets:
        print(f'no flag sets for {version} in {a.flag_sets}: no catalogues'); return
    print(f'flag sets: {src} ({len(flag_sets)})')
    names = sorted(n for n in os.listdir(a.vdir) if n.endswith('.json') and n != 'index.json')
    keys = [json.load(open(os.path.join(a.vdir, n)))['key'] for n in names]
    keys = [k for k in keys if k['platform'] == sys.platform]
    with ProcessPoolExecutor(max_workers=max(1, a.jobs)) as ex:
        results = list(ex.map(_matrix_job, keys, [flag_sets] * len(keys), [a.vdir] * len(keys)))
    failed = [(n, e) for n, e in results if e]
    for n, e in failed: print('FAILED', n, e, flush=True)
    print(f'{len(results) - len(failed)}/{len(results)} flag catalogues in {a.vdir}/flags')
    if failed: raise SystemExit(f'{len(failed)} flag catalogues failed')


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    def key_args(c):
        c.add_argument('--auth', default='oauth', choices=['oauth', 'apikey']); c.add_argument('--shell', default='zsh')
        c.add_argument('--model', default='haiku'); c.add_argument('--mode', default='print', choices=['print', 'interactive'])
    t = sub.add_parser('attribute', help='private: flag snapshots -> the minimal flag sets that change the text')
    t.add_argument('--snapshots', nargs='+', required=True); t.add_argument('--out', required=True, help='flag-sets JSON')
    key_args(t)
    c = sub.add_parser('catalogue', help='public: flag sets -> fragments for one entry (reproducible, no snapshot)')
    c.add_argument('--flag-sets', required=True); c.add_argument('--out', required=True, help='registry version dir')
    c.add_argument('--entries', help='the published entries of this version (checks the base template)')
    c.add_argument('--plaintext', action='store_true')
    key_args(c)
    m = sub.add_parser('matrix', help='public: a catalogue for every entry built here (registry CI)')
    m.add_argument('--flag-sets', required=True); m.add_argument('vdir', help='DIR/<version> holding the entries')
    m.add_argument('--jobs', type=int, default=4)
    a = ap.parse_args()
    {'attribute': cmd_attribute, 'catalogue': cmd_catalogue, 'matrix': cmd_matrix}[a.cmd](a)


if __name__ == '__main__':
    main()
