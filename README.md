# claude-code-reference

**Research prototype.** This is a signed, reproducible catalogue of what a *clean* Claude Code sends to the model: system prompt, tools and context, for each Claude Code version, OS, auth mode, shell, model and mode (interactive or `-p`).

It exists so a verifier can tell **text Claude Code wrote** apart from **text a user's setup added**: `--append-system-prompt`, a personal CLAUDE.md, memory, hooks, plugins, MCP servers. Anything in a session's proven request that the entry doesn't explain is shown to human reviewers as possible prompt injection.

It's part of an experiment in certifying agent-written code. Details are in the project's design notes (`REGISTRY_PLAN.md`).

## What's in an entry
`entries/<version>/<os>-<auth>-<shell>-<model>-<mode>.json`, plus a signed `index.json` per version.

- **Hashes only.** Every line of Claude Code's text is stored as a truncated SHA-256; this repository publishes no Claude Code text. Matching needs only equality: the verifier hashes the session's own lines and aligns them, place by place, with the entry.
- **Slots** mark the parts that depend on the repository or machine:
  - `<SLOT claude_md>`, `<SLOT recent_commits>` and `<SLOT prompt>` are block slots. The verifier fills them from the **base commit** of the change (and the session's own prompt), never from the contributor's machine;
  - paths, dates, OS details, branch and git user are normalized line slots.
- **Two variants:** `claude_md` (the repo has a root `CLAUDE.md`) and `none`.
- **`source`:** the npm package and its `dist.integrity`, the hash of the binary, and the generator commit.

## How entries are made (`generator/`)
- `generate.py` runs the exact npm release with an **empty HOME, a dummy token and a local fake API**. No account and no tokens are involved, and nothing reaches Anthropic: all other network access goes to a closed proxy port, so no live feature flags are fetched and entries hold Claude Code's defaults.
- For every key it captures two fixture repos that differ in every repo input. After slot substitution both must give the same template, otherwise the build fails: something unmodelled changed the request.
- It also repeats one capture, which must give byte-identical output.
- Interactive sessions are captured by driving the TUI through a pty (ConPTY via `pywinpty` on Windows).

The workflow `.github/workflows/generate.yml`:
1. runs daily (or by hand for a given version);
2. builds 72 entries per version: interactive and `-p` × OAuth and API key × opus, sonnet and haiku, for Linux and macOS (bash, zsh) and Windows (Git Bash; PowerShell as the primary shell). The CPU architecture doesn't change the request (darwin-x64 and darwin-arm64 give identical entries);
3. writes `index.json` with each entry's SHA-256;
4. signs every file with a **GitHub artifact attestation** (Sigstore, `actions/attest-build-provenance`).

## Checking an entry yourself
```sh
gh attestation verify entries/<version>/index.json --repo esteveste/claude-code-reference \
  --signer-workflow esteveste/claude-code-reference/.github/workflows/generate.yml --source-ref refs/heads/main
# reproduce: install the same release, regenerate, compare the variants (not the `source` block)
npm i -g @anthropic-ai/claude-code@<version>
python3 generator/generate.py entry --out /tmp/regen --auth oauth --shell zsh --model haiku --mode print
```

## What it does not cover (yet)
- **Account feature flags:** text that depends on a user's account or plan isn't in the entries yet. A verifier shows it for review. The plan is a per-flag catalogue built the same offline way.
- **Other CLAUDE.md files:** only a root `CLAUDE.md` is modelled; `.claude/CLAUDE.md`, nested and parent-directory files are not.
- **Shell versions on macOS:** entries use the system `/bin/bash` (3.2) and `/bin/zsh`. Homebrew bash changes the Bash tool's description.
- **Windows without Git Bash** (`Shell: PowerShell`, the PowerShell tool only): no entries, since the runners always have Git for Windows. Such sessions get no reference, so everything is shown.
