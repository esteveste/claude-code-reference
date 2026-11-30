"""Reference harness: which parts of the model's context can the verifier reproduce?

The proofs show exactly what the model saw, but not who wrote each part: Claude Code builds the
request on the contributor's machine, mixing its own text with whatever the contributor's setup adds
(--append-system-prompt, ~/.claude/CLAUDE.md, memory, hooks, MCP servers, output styles…).

So the verifier runs the *same Claude Code version* in a clean environment (empty HOME, dummy API
key, a clone of the base commit) against a fake API that records the request. Anything the
contributor's model saw that the clean run doesn't produce, and that isn't otherwise verified (proven
model output, replayed tool results, trusted web content), is shown to the reviewer as potential
prompt injection. Text the clean run has but the contributor's doesn't is shown too (removed
guardrails).
"""
import difflib, hashlib, json, os, re, shutil, subprocess, sys, tempfile, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def claude_version(user_agent):
    m = re.search(r'claude-cli/(\d+\.\d+\.\d+)', user_agent or '')
    return m.group(1) if m else None


# ---------------------------------------------------------------- fake API
class FakeAPI:
    """Records /v1/messages request bodies and answers with a one-word end_turn (no tool calls)."""
    def __init__(self):
        self.requests, self.headers = [], []  # headers: names only (values may hold the user's token)
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def _send(self, body, ct='application/json'):
                self.send_response(200); self.send_header('content-type', ct)
                self.send_header('content-length', str(len(body))); self.end_headers(); self.wfile.write(body)

            def do_HEAD(self): self.send_response(200); self.end_headers()
            def do_GET(self): self._send(b'{}')

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('content-length', 0)))
                if not self.path.startswith('/v1/messages') or '/count_tokens' in self.path:
                    return self._send(b'{"input_tokens": 1}')
                req = json.loads(body); outer.requests.append(req)
                outer.headers.append(sorted(k.lower() for k in self.headers.keys()))
                if not req.get('stream'):
                    return self._send(json.dumps({'id': 'msg_ref', 'type': 'message', 'role': 'assistant',
                                      'model': req.get('model'), 'content': [{'type': 'text', 'text': 'ok'}],
                                      'stop_reason': 'end_turn', 'usage': {'input_tokens': 1, 'output_tokens': 1}}).encode())
                ev = [{'type': 'message_start', 'message': {'id': 'msg_ref', 'type': 'message', 'role': 'assistant',
                       'model': req.get('model'), 'content': [], 'stop_reason': None,
                       'usage': {'input_tokens': 1, 'output_tokens': 1}}},
                      {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}},
                      {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': 'ok'}},
                      {'type': 'content_block_stop', 'index': 0},
                      {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}, 'usage': {'output_tokens': 1}},
                      {'type': 'message_stop'}]
                self._send(''.join(f'event: {e["type"]}\ndata: {json.dumps(e)}\n\n' for e in ev).encode(),
                           'text/event-stream')

        self.srv = ThreadingHTTPServer(('127.0.0.1', 0), H)
        self.url = f'http://127.0.0.1:{self.srv.server_address[1]}'
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self): self.srv.shutdown()


def strict_args(memdir):
    """Claude Code flags for a session whose context matches the clean reference: project settings only
    (no user/local settings, hooks, plugins, skills, output styles or user CLAUDE.md), no MCP servers,
    and auto-memory pointed at an empty directory. The memory instructions stay, so the system prompt is
    still Claude Code's default; only the saved memories are left out. Account-dependent text (feature
    flags, plan) is not affected: no flag controls it."""
    return ['--setting-sources', 'project', '--strict-mcp-config',
            '--settings', json.dumps({'autoMemoryDirectory': memdir})]


def claude_exe():
    """The Claude Code executable: $CCERT_CLAUDE_BIN, else `claude` on PATH. On Windows npm installs a
    `claude.cmd` shim; the native `claude.exe` it wraps is run directly (no cmd.exe argument quoting)."""
    exe = os.environ.get('CCERT_CLAUDE_BIN') or shutil.which('claude')
    if exe and os.name == 'nt' and exe.lower().endswith(('.cmd', '.ps1', '.bat')):
        real = os.path.join(os.path.dirname(exe), 'node_modules', '@anthropic-ai', 'claude-code', 'bin', 'claude.exe')
        if os.path.exists(real): return real
    return exe


def shell_key(text):
    """The registry's shell key from a request's `Shell:` env line (or a JSON dump of the request):
    'bash', 'zsh', … on macOS/Linux; on Windows 'bash' (Git Bash), 'powershell-primary' (Git Bash present,
    PowerShell tool turned on) or 'powershell' (no Git Bash)."""
    m = re.search(r'Shell: ([^\n"\\]*)', text or '')
    if not m: return None
    v = m.group(1).strip()
    if v.startswith('PowerShell (primary)'): return 'powershell-primary'
    if v.startswith('PowerShell'): return 'powershell'
    w = re.match(r'\w+', v)
    return w and w.group(0)


WIN_KEEP = ('SYSTEMROOT', 'SYSTEMDRIVE', 'WINDIR', 'COMSPEC', 'PATHEXT', 'TEMP', 'TMP', 'PROGRAMFILES',
            'PROGRAMFILES(X86)', 'PROGRAMW6432', 'PROGRAMDATA', 'COMMONPROGRAMFILES', 'NUMBER_OF_PROCESSORS',
            'PROCESSOR_ARCHITECTURE', 'OS')


def clean_env(home, auth='oauth', shell=None, extra=None):
    """The environment of a clean Claude Code run: an empty HOME and a dummy token.
    shell: a shell path on macOS/Linux; a shell key on Windows ('bash' = Git Bash, auto-detected;
    'powershell-primary' = the PowerShell tool turned on)."""
    env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': home, 'TERM': 'dumb', 'LANG': 'C.UTF-8',
           'DISABLE_AUTOUPDATER': '1'}
    if os.name == 'nt':
        env.update({k: os.environ[k] for k in WIN_KEEP if k in os.environ})
        env.update(USERPROFILE=home, APPDATA=os.path.join(home, 'AppData', 'Roaming'),
                   LOCALAPPDATA=os.path.join(home, 'AppData', 'Local'))
        # Say it explicitly: with an API key, Claude Code 2.1.332 turns the PowerShell tool on (as the
        # primary shell) when the variable is unset, so 'bash' would silently be 'powershell-primary'.
        if shell == 'powershell-primary': env['CLAUDE_CODE_USE_POWERSHELL_TOOL'] = '1'
        elif shell in (None, 'bash'): env['CLAUDE_CODE_USE_POWERSHELL_TOOL'] = '0'
        else: raise ValueError(f'no clean Windows setup for shell {shell!r}')
    else:
        env['SHELL'] = shell or '/bin/bash'
    if auth == 'oauth': env['CLAUDE_CODE_OAUTH_TOKEN'] = DUMMY_OAUTH
    else: env['ANTHROPIC_API_KEY'] = DUMMY_APIKEY
    # Offline: every HTTP(S) request except the fake API (localhost) goes to a closed port. Otherwise
    # Claude Code fetches live feature flags (it does with an API key), and the reference would depend
    # on the flags of the moment and on whether they arrived before the first request.
    env.update({k: OFFLINE_PROXY for k in ('HTTPS_PROXY', 'HTTP_PROXY', 'https_proxy', 'http_proxy')})
    env.update(NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost')
    env.update(extra or {})
    return env


def installed_version(exe=None):
    exe = exe or claude_exe()
    if not exe:
        return None
    try:
        return subprocess.run([exe, '--version'], capture_output=True, text=True, timeout=30).stdout.split()[0]
    except (OSError, IndexError, subprocess.TimeoutExpired):
        return '?'


def capture(args, cwd, env, timeout=180):
    """Run `claude <args>` against a fake API (no tokens used) and return
    (main-thread request or None, all requests, header names of the first main-thread request)."""
    exe = claude_exe()
    api = FakeAPI()
    try:
        subprocess.run([exe, *args], cwd=cwd, env=dict(env, ANTHROPIC_BASE_URL=api.url), stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        pass
    api.close()
    i = next((k for k, r in enumerate(api.requests) if r.get('tools')), None)
    return (api.requests[i] if i is not None else None), api.requests, (api.headers[i] if i is not None else [])


ANSI = re.compile(rb'\x1b\[[0-9;?<>=]*[A-Za-z~]|\x1b\][^\x07]*\x07|\x1b[()][A-Z0-9]')


READY = '\u276f'  # "❯": the TUI's input prompt; it appears once the input box is up


def _drive(read, write, alive, api, prompt, timeout):
    """Drive the TUI by what it shows, not by fixed sleeps: wait for the input prompt, type the
    prompt, wait until it is echoed, press Enter, and stop as soon as the main-thread request arrives.
    Every step has a fallback deadline, so a changed UI makes a capture slower, never wrong (the
    request is what is recorded, not the screen). Returns the raw screen bytes."""
    import time
    squash = lambda x: re.sub(r'\s+', '', x)
    screen, state, t0, t_state = b'', 'boot', time.time(), time.time()
    while time.time() - t0 < timeout and alive():
        screen += read()
        text = ANSI.sub(b'', screen).decode('utf-8', 'replace')
        now = time.time()
        if any(q.get('tools') for q in api.requests):
            break
        if state == 'boot' and (READY in text or now - t0 > 15):
            time.sleep(0.3); write(prompt); state, t_state = 'typed', now
        elif state == 'typed' and (squash(prompt) in squash(text.rsplit(READY, 1)[-1]) or now - t_state > 5):
            write('\r'); state, t_state = 'sent', now
        elif state == 'sent' and now - t_state > 10:  # Enter got lost: try once more
            write('\r'); state, t_state = 'resent', now
        time.sleep(0.05)
    return screen


def capture_interactive(cwd, env, prompt='Reply ok.', model='haiku', timeout=90, log=None):
    """Capture the first main-thread request of an *interactive* session: the TUI is driven through a
    pty (ConPTY on Windows) against the fake API. HOME must already mark `cwd` as trusted and
    onboarding as done (see trusted_home). Returns (main-thread request or None, all requests)."""
    import time
    exe = claude_exe()
    api = FakeAPI()
    env = dict(env, ANTHROPIC_BASE_URL=api.url, TERM='xterm-256color', COLUMNS='120', LINES='40')
    if os.name == 'nt':
        return _capture_interactive_conpty(exe, cwd, env, api, prompt, model, timeout, log)
    import pty, select
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(cwd)
        os.execve(exe, [exe, '--model', model], env)

    def read():
        out = b''
        while select.select([fd], [], [], 0)[0]:
            try: chunk = os.read(fd, 65536)
            except OSError: break
            if not chunk: break
            out += chunk
        return out
    screen = b''
    try:
        screen = _drive(read, lambda x: os.write(fd, x.encode()), lambda: True, api, prompt, timeout)
    finally:
        if log: open(log, 'wb').write(ANSI.sub(b'', screen))
        for sig in (15, 9):  # the child leads its own session (pty.fork): stop the whole group
            try: os.killpg(pid, sig)
            except OSError: pass
            for _ in range(20):
                if os.waitpid(pid, os.WNOHANG)[0]: break
                time.sleep(0.1)
            else: continue
            break
        try: os.close(fd)
        except OSError: pass
        api.close()
    return next((q for q in api.requests if q.get('tools')), None), api.requests


def _capture_interactive_conpty(exe, cwd, env, api, prompt, model, timeout, log):
    """Windows: Python's pty module is POSIX-only, so the TUI is driven through ConPTY (pywinpty).
    PtyProcess.read blocks, so a daemon thread drains the screen into a buffer."""
    from winpty import PtyProcess  # pip install pywinpty
    proc = PtyProcess.spawn([exe, '--model', model], cwd=cwd, env=env, dimensions=(40, 120))
    buf, lock = [], threading.Lock()

    def drain():
        while True:
            try: chunk = proc.read(65536)
            except Exception: return
            with lock: buf.append(chunk)
    threading.Thread(target=drain, daemon=True).start()

    def read():
        with lock:
            out = ''.join(buf); buf.clear()
        return out.encode('utf-8', 'replace')
    screen = b''
    try:
        screen = _drive(read, proc.write, proc.isalive, api, prompt, timeout)
    finally:
        if log: open(log, 'wb').write(ANSI.sub(b'', screen))
        try: proc.terminate(force=True)
        except Exception: pass
        api.close()
    return next((q for q in api.requests if q.get('tools')), None), api.requests


OFFLINE_PROXY = 'http://127.0.0.1:9'  # the discard port: nothing listens there
DUMMY_OAUTH, DUMMY_APIKEY = 'sk-ant-oat01-reference-dummy', 'sk-ant-reference-dummy'


def trusted_home(home, cwd, api_key=None, extra=None):
    """~/.claude.json for a clean HOME in which the TUI starts without onboarding, trust or API-key
    prompts. The interactive TUI only uses an ANTHROPIC_API_KEY from the environment once it has been
    approved (`-p` uses it directly), so the dummy key is pre-approved (Claude Code stores its last 20
    characters)."""
    os.makedirs(home, exist_ok=True)
    cfg = {'hasCompletedOnboarding': True, 'theme': 'dark',
           'projects': {p: {'hasTrustDialogAccepted': True, 'hasCompletedProjectOnboarding': True}
                        for p in {os.path.realpath(cwd), os.path.realpath(cwd).replace('\\', '/')}}}
    if api_key:
        cfg['customApiKeyResponses'] = {'approved': [api_key[-20:]], 'rejected': []}
    cfg.update(extra or {})  # e.g. a seeded feature-flag cache (registry/flags.py)
    json.dump(cfg, open(os.path.join(home, '.claude.json'), 'w'))


def session_mode(req):
    """'interactive' or 'print', from the proven billing header Claude Code puts in the system prompt."""
    m = re.search(r'cc_entrypoint=([\w-]+)', _system_text(req or {}))
    return {'cli': 'interactive', 'sdk-cli': 'print'}.get(m.group(1)) if m else None


def capture_reference(repo, base, branch, prompt, model, version, shell=None, auth='oauth', timeout=180,
                      mode='print', platform=None):
    """Run a clean Claude Code of the same version in a clone of `base`, in the session's mode
    (`-p`, or the interactive TUI through a pty).
    Returns (first main-thread request, cwd of the clean run, reason if unavailable)."""
    exe = claude_exe()
    if not exe:
        return None, None, 'Claude Code is not installed on the verifier'
    if platform and platform != sys.platform:
        # The prompt depends on the OS: a reference built on another OS would flag (or accept) the wrong text.
        return None, None, f'the session ran on {platform}, the verifier on {sys.platform}'
    have = installed_version(exe)
    if have != version:
        return None, None, f'the session used Claude Code {version}, the verifier has {have}'
    work = os.path.realpath(tempfile.mkdtemp(prefix='ccert-ref-'))
    home, clone = os.path.join(work, 'home'), os.path.join(work, 'repo')
    os.makedirs(home)
    subprocess.run(['git', 'clone', '-q', '--no-hardlinks', repo, clone], capture_output=True)
    subprocess.run(['git', '-C', clone, 'checkout', '-q', '-B', branch or 'main', base], capture_output=True)
    # Tool descriptions depend on the shell, and the prompt on the auth mode: match the session's.
    sh = shell if os.name == 'nt' else ((shell and shutil.which(shell)) or '/bin/bash')
    env = clean_env(home, auth, sh)
    if mode == 'interactive':
        trusted_home(home, clone, api_key=env.get('ANTHROPIC_API_KEY'))
        req, _ = capture_interactive(clone, env, model=model, timeout=min(timeout, 90))
        return req, clone, (None if req else 'the clean interactive run sent no main-thread request')
    req, _, _ = capture(['-p', prompt, '--model', model], clone, env, timeout)
    return req, clone, (None if req else 'the clean run sent no main-thread request')


# ---------------------------------------------------------------- normalization (slots)
# Lines Claude Code fills in from the contributor's machine or account. Shown in their own group.
ENV_LINES = re.compile(r"^(# userEmail|The user's email address is |Git user: |Main branch \(you will usually use this for PRs\): "
                       r"|Current branch: )")
ENV_KEYS = re.compile(r'^(\s*-?\s*)(Platform|OS Version|Shell|Primary working directory|Today\'s date is|Is a git repository'
                      r'|Scratchpad directory)\b.*$')


def cwd_forms(cwd):
    """The spellings of a working directory that can appear in a request, longest first. A Windows path
    can appear with backslashes, with forward slashes, in Git Bash form (/c/Users/...), and JSON-escaped
    (tool definitions are compared as JSON)."""
    if not cwd: return []
    forms = {cwd}
    if '\\' in cwd or re.match(r'^[A-Za-z]:', cwd):
        fwd = cwd.replace('\\', '/')
        forms |= {fwd, cwd.replace('\\', '\\\\')}
        m = re.match(r'^([A-Za-z]):/(.*)$', fwd)
        if m: forms.add(f'/{m.group(1).lower()}/{m.group(2)}')
    return sorted(forms, key=len, reverse=True)


def norm(line, cwd):
    """A line with its slot values replaced by slot names. Slots are the values Claude Code fills in
    from the machine or session (paths, dates, OS details); everything else must match literally."""
    for v in cwd_forms(cwd): line = line.replace(v, '<CWD>')
    line = re.sub(r'`?[^\s`]*[/\\]+\.claude[/\\]+projects[/\\]+[^\s`]*`?', '<MEMDIR>', line)
    # strict mode's own (empty) memory dir; the wording varies by model ("memory system at", "memory at")
    line = re.sub(r'(\bmemory(?: system)? at )`[^`]*`', r'\1<MEMDIR>', line)
    line = re.sub(r'\b\d{4}-\d{2}-\d{2}\b', '<DATE>', line)
    # The billing header's last version component depends on the prompt (M0 E2), not on the setup.
    line = re.sub(r'(cc_version=\d+\.\d+\.\d+)\.\w+', r'\1.<N>', line)
    m = ENV_KEYS.match(line)
    if m: return m.group(1) + m.group(2) + ' <ENV>'
    m = ENV_LINES.match(line.strip())
    if m: return m.group(1) + '<ENV>'
    return line.rstrip()


def _blocks(content):
    return [{'type': 'text', 'text': content}] if isinstance(content, str) else (content or [])


def _system_text(req):
    return '\n'.join(b.get('text', '') for b in _blocks(req.get('system')))


def _block_lines(b):
    if b.get('type') == 'text':
        return b['text'].splitlines()
    if b.get('type') == 'tool_result':
        c = b.get('content', '')
        t = c if isinstance(c, str) else '\n'.join(x.get('text', '') for x in c if isinstance(x, dict))
        return [l for rm in re.findall(r'<system-reminder>.*?</system-reminder>', t, re.S) for l in rm.splitlines()]
    if b.get('type') in ('image', 'document'):
        return []
    return json.dumps(b, indent=1, sort_keys=True).splitlines()


def _context_texts(req):
    """(where, text) for every non-model text in the request: typed prompts, reminders, context.
    Newer models also get `role: "system"` messages inside `messages` (skills, MCP instructions,
    deferred tools); they are client-produced context like any user-side text."""
    out = []
    for i, m in enumerate(req.get('messages', [])):
        role = m.get('role')
        if role == 'assistant': continue
        for b in _blocks(m['content']):
            if b.get('type') == 'text':
                out.append((f'{role} message {i}', b['text']))
            elif b.get('type') == 'tool_result':
                for rm in re.findall(r'<system-reminder>.*?</system-reminder>', '\n'.join(_block_lines(b)), re.S):
                    out.append((f'reminder appended to tool result {b["tool_use_id"][-8:]}', rm))
            elif b.get('type') not in ('image', 'document'):
                out.append((f'{role} message {i} ({b.get("type")} block)', json.dumps(b, indent=1, sort_keys=True)))
    return out


def _tool_lines(t):
    """A tool definition as readable lines: the description line by line, then the schema."""
    rest = {k: v for k, v in t.items() if k != 'description'}
    return (t.get('description') or '').splitlines() + json.dumps(rest, indent=1, sort_keys=True).splitlines()


# ---------------------------------------------------------------- template + positional match
BLOCK = '<<block>>'


def locations(req):
    """The places Claude Code puts context, in order, each as a list of raw lines:
    'system prompt', then '<role> message <k>' for the k-th non-assistant message of each role.
    Blocks inside a location are separated by a marker line, so a block can't merge with its neighbour."""
    out = {'system prompt': []}
    for b in _blocks(req.get('system')):
        out['system prompt'] += [BLOCK] + b.get('text', '').splitlines()
    seen = {}
    for m in req.get('messages', []):
        role = m.get('role')
        if role == 'assistant': continue
        k = seen.get(role, 0); seen[role] = k + 1
        lines = []
        for b in _blocks(m.get('content')):
            lines += [BLOCK] + _block_lines(b)
        out[f'{role} message {k}'] = lines
    return out


def template(ref, ref_cwd, meta=None):
    """A clean request as a template: each location's lines with slot values replaced by slot names,
    and each tool's normalized definition (whole, and line by line). This is the plaintext form;
    hash_template() turns it into the hash-only form the public registry stores."""
    tools = {}
    for t in ref.get('tools', []):
        tools[t.get('name')] = {'whole': norm(json.dumps(t, sort_keys=True), ref_cwd),
                                'lines': [norm(l, ref_cwd) for l in _tool_lines(t)]}
    return {'schema': 1, 'hashed': False, 'meta': meta or {},
            'locations': {w: [norm(l, ref_cwd) for l in ls] for w, ls in locations(ref).items()},
            'tools': tools}


def slot_values(repo, rev, prompts):
    """The lines that go into a registry template's slots, computed from the base commit (never from
    the contributor's machine), plus the session's own first prompt."""
    md = subprocess.run(['git', '-C', repo, 'show', f'{rev}:CLAUDE.md'], capture_output=True)
    log = subprocess.run(['git', '-C', repo, 'log', '-n', '5', '--format=%h %s', rev], capture_output=True, text=True)
    return {'claude_md': md.stdout.decode('utf-8', 'replace').splitlines() if md.returncode == 0 else [],
            'recent_commits': log.stdout.splitlines(),
            'prompt': (prompts or [''])[0].splitlines()}


def line_hash(line):
    return hashlib.sha256(line.encode()).hexdigest()[:32]


def is_marker(x):
    return x == BLOCK or x.startswith('<SLOT ')


def hash_template(tpl):
    """The template with every line of Claude Code text replaced by its hash (block markers and slot
    markers stay). The registry publishes only this form: matching needs equality, not the text."""
    H = lambda x: x if is_marker(x) else line_hash(x)
    return dict(tpl, hashed=True,
                locations={w: [H(l) for l in ls] for w, ls in tpl['locations'].items()},
                tools={n: {'whole': line_hash(t['whole']), 'lines': [line_hash(l) for l in t['lines']]}
                       for n, t in tpl['tools'].items()})


def fill_slots(tpl, values):
    """Replace `<SLOT name>` lines by the lines the verifier computed for that slot (from the base
    commit, or the session's own prompt), in the template's form (hashed or not).
    Also records, per location, `origin`: for each filled line the index of the template line it came
    from (a slot's lines all map to the slot marker), so a span of the filled template can be named by
    its position in the unfilled entry (flag fragments are stored that way)."""
    K = line_hash if tpl.get('hashed') else (lambda x: x)
    def fill(ls):
        out, origin = [], []
        for u, l in enumerate(ls):
            if l.startswith('<SLOT '):
                vs = [K(norm(v, None)) for v in values.get(l[6:-1], [])]
                out += vs; origin += [u] * len(vs)
            else:
                out.append(l); origin.append(u)
        return out, origin
    filled = {w: fill(ls) for w, ls in tpl['locations'].items()}
    return dict(tpl, locations={w: f[0] for w, f in filled.items()}, origin={w: f[1] for w, f in filled.items()},
                unfilled_len={w: len(ls) for w, ls in tpl['locations'].items()})


def spans(ref_lines, got, origin=None, unfilled_len=None):
    """The non-equal spans of `got` aligned against `ref_lines`: (tag, i1, i2, j1, j2, at), where
    `at` = (u1, u2) is the span's position in the unfilled template (None if it cuts into a slot's
    lines). Pure insertions and deletions are slid as far up as they can go (like git's diff
    sliding), so the same change gets the same position whatever the surrounding text.
    The generator (registry/flags.py) and the verifier both call this, so a flag fragment recorded by
    the generator is found by the verifier at exactly the same position."""
    origin = origin if origin is not None else list(range(len(ref_lines)))
    n_u = unfilled_len if unfilled_len is not None else len(ref_lines)
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ref_lines, got, autojunk=False).get_opcodes():
        if tag == 'equal': continue
        if tag == 'insert':
            while i1 > 0 and j1 > 0 and got[j1 - 1] == ref_lines[i1 - 1] and got[j2 - 1] == got[j1 - 1]:
                i1 -= 1; i2 -= 1; j1 -= 1; j2 -= 1
        elif tag == 'delete':
            while i1 > 0 and j1 > 0 and got[j1 - 1] == ref_lines[i1 - 1] and ref_lines[i2 - 1] == ref_lines[i1 - 1]:
                i1 -= 1; i2 -= 1; j1 -= 1; j2 -= 1
        def pos(i):  # index in the unfilled template of the boundary before filled line i
            if i >= len(origin): return n_u
            if i > 0 and origin[i - 1] == origin[i]: return None  # inside one slot's lines
            return origin[i]
        u1, u2 = pos(i1), pos(i2)
        out.append((tag, i1, i2, j1, j2, (u1, u2) if u1 is not None and u2 is not None else None))
    return out


def flag_index(frags):
    """Lookup tables for a registry entry's flag fragments (one variant): spans by
    (location, u1, u2, added line hashes) and tools by (name, whole-definition hash or None)."""
    sp = {(f['where'], f['at'][0], f['at'][1], tuple(f['add'])): f['flags'] for f in frags.get('spans', [])}
    tl = {(f['name'], f.get('whole')): f['flags'] for f in frags.get('tools', [])}
    return sp, tl


def flag_label(flags):
    return ' + '.join(f'{k}={v if isinstance(v, (str, int, float, bool)) or v is None else "<" + type(v).__name__ + ">"}'
                      for k, v in sorted(flags.items()))


def review(main_reqs, ref, cwd, ref_cwd, prompts, tpl=None, flags=None):
    """Compare the proven main-thread requests with the clean reference (or a stored template).

    The first request is matched *by position*: each location (system prompt, k-th user message,
    k-th system message) is aligned with the same location of the template, so reference text only
    counts as reproduced where Claude Code puts it. Later requests add conversation turns the
    reference can't have; their new context (reminders, hook output) is compared by membership.
    Works with plaintext templates and with hash-only (registry) templates.
    flags: the registry entry's flag fragments for this variant (registry/flags.py). A span or tool that
    equals a fragment *at its exact position* is not a finding: it goes to 'flagged', labeled with the
    account flags that make Claude Code send it, and is always shown (collapsed).
    Returns {'added': [(where, [lines])], 'removed': [(where, [lines])], 'tools_added': [...], ...}."""
    prompt_lines = {norm(l, cwd) for p in prompts for l in p.splitlines()}
    out = {'added': [], 'removed': [], 'tools_added': [], 'tools_changed': [], 'tools_removed': [], 'environment': [],
           'reference': bool(ref or tpl), 'matched': [], 'tools_matched': [], 'flagged': []}
    if not (ref or tpl):
        # No reference: nothing in the context can be attributed to Claude Code, so show it all.
        seen = set()
        for r in main_reqs[:1]:
            out['added'].append(('system prompt', _system_text(r).splitlines()))
            for where, t in _context_texts(r):
                if t not in seen: seen.add(t); out['added'].append((where, t.splitlines()))
        return out
    tpl = tpl or template(ref, ref_cwd)
    hashed = tpl.get('hashed')
    K = (lambda x: x if is_marker(x) else line_hash(x)) if hashed else (lambda x: x)
    tlocs, ttools = tpl['locations'], tpl['tools']
    fspans, ftools = flag_index(flags or {})
    shown, flagged_seen = set(), {}

    def flagged(what, label, lines, removed=0):
        # One item per fragment: the same text in later requests' system prompts is not listed again.
        m = re.match(r'^(.*) \(request (\d+)\)$', what)
        base, req = (m.group(1), int(m.group(2))) if m else (what, None)
        key = (base, label, tuple(lines), removed)
        if key not in flagged_seen:
            flagged_seen[key] = {'where': base, 'flags': label, 'lines': lines, 'removed': removed, 'requests': []}
            out['flagged'].append(flagged_seen[key])
        if req is not None: flagged_seen[key]['requests'].append(req)

    def ref_text(lines):
        lines = [l for l in lines if not is_marker(l) and l.strip()]
        if hashed and lines:
            return [f'({len(lines)} line(s) of Claude Code text; the registry stores hashes only)']
        return lines

    def add(where, lines):
        lines = [l for l in lines if l.strip() and l != BLOCK]
        for l in [l for l in lines if ENV_LINES.match(l.strip())]:
            if l not in out['environment']: out['environment'].append(l)
        lines = [l for l in lines if not ENV_LINES.match(l.strip()) and norm(l, cwd) not in prompt_lines]
        key = '\n'.join(lines)
        if lines and key not in shown:
            shown.add(key); out['added'].append((where, lines))

    def align(where, label, raw, record_removed):
        ref_lines = tlocs.get(where, [])
        got = [K(norm(l, cwd)) for l in raw]
        if record_removed:  # what the reference accepted (first request only)
            for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ref_lines, got, autojunk=False).get_opcodes():
                kept = [l for l in raw[j1:j2] if l != BLOCK and l.strip()] if tag == 'equal' else []
                if kept: out['matched'].append((label, kept))
        for tag, i1, i2, j1, j2, at in spans(ref_lines, got, tpl.get('origin', {}).get(where),
                                             tpl.get('unfilled_len', {}).get(where)):
            hit = at is not None and fspans.get((where, at[0], at[1], tuple(got[j1:j2])))
            if hit:
                flagged(label, flag_label(hit), [l for l in raw[j1:j2] if l != BLOCK and l.strip()],
                        len([l for l in ref_lines[i1:i2] if not is_marker(l)]))
                continue
            if tag in ('insert', 'replace'):
                add(label, raw[j1:j2])
            if tag in ('delete', 'replace') and record_removed:
                rm = ref_text(ref_lines[i1:i2])
                if rm: out['removed'].append((where, rm))

    first_texts = set()
    for k, r in enumerate(main_reqs):
        locs = locations(r)
        if k == 0:
            for where, raw in locs.items():
                align(where, where if where != 'system prompt' else 'system prompt (request 1)', raw, True)
            for where in tlocs:
                if where not in locs:
                    rm = ref_text(tlocs[where])
                    if rm: out['removed'].append((where, rm))
            first_texts = {t for _, t in _context_texts(r)}
        else:
            # The system prompt is re-sent every turn; it must still match the template by position.
            align('system prompt', f'system prompt (request {k + 1})', locs['system prompt'], False)
            ref_ctx = {l for ls in tlocs.values() for l in ls}
            for where, t in _context_texts(r):
                if t in first_texts: continue
                add(where, [l for l in t.splitlines() if K(norm(l, cwd)) not in ref_ctx])
        for t in r.get('tools', []):
            name = t.get('name')
            whole = norm(json.dumps(t, sort_keys=True), cwd)
            hit = ftools.get((name, K(whole)))
            if hit:
                if k == 0: flagged(f'tool {name}', flag_label(hit), [f'(tool {"added" if name not in ttools else "changed"}: '
                                                                     f'{(t.get("description") or "").splitlines()[:1]})'])
            elif name not in ttools:
                if name not in [x[0] for x in out['tools_added']]:
                    out['tools_added'].append((name, (t.get('description') or '')[:2000]))
            elif K(whole) == ttools[name]['whole']:
                if k == 0: out['tools_matched'].append(name)
            elif name not in [x[0] for x in out['tools_changed']]:
                raw = _tool_lines(t)
                got = [K(norm(x, cwd)) for x in raw]
                a = ttools[name]['lines']
                diff = []
                for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, got, autojunk=False).get_opcodes():
                    if tag in ('delete', 'replace'):
                        diff += ['-' + x for x in ref_text(a[i1:i2])] if hashed else ['-' + x for x in a[i1:i2]]
                    if tag in ('insert', 'replace'):
                        diff += ['+' + x for x in raw[j1:j2]]
                if diff: out['tools_changed'].append((name, diff))
        if k == 0:
            names = {t.get('name') for t in r.get('tools', [])}
            out['tools_removed'] = []
            for n in sorted(n for n in ttools if n not in names):
                if (n, None) in ftools: flagged(f'tool {n}', flag_label(ftools[(n, None)]), ['(tool removed)'])
                else: out['tools_removed'].append(n)
    return out


def finding_id(lines):
    return hashlib.sha256('\n'.join(re.sub(r'\s+', ' ', l).strip() for l in lines).encode()).hexdigest()[:12]


def apply_known(rv, known):
    """Move findings whose id the (trusted, base-branch) policy lists as known harness variants."""
    rv['known'] = []
    for key in ('added', 'tools_added', 'tools_changed'):
        keep = []
        for where, x in rv[key]:
            lines = x if isinstance(x, list) else x.splitlines()
            if key == 'tools_changed':
                # Identify a changed tool by the session's own lines plus how many reference lines it
                # lacks, so the id is the same whether the reference is plaintext or hash-only.
                gone = sum(int(m.group(1)) if (m := re.match(r'^-\((\d+) line\(s\) of Claude Code text', l)) else 1
                           for l in lines if l.startswith('-'))
                lines = [l for l in lines if l.startswith('+')] + [f'-{gone}']
            fid = finding_id(lines)
            (rv['known'] if fid in known else keep).append((where, x, fid, known.get(fid)))
        rv[key] = keep
    return rv


def count(rv):
    return len(rv['added']) + len(rv['tools_added']) + len(rv['tools_changed'])
