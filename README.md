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
1. runs daily and builds every version an npm dist-tag points to (`stable`, `latest` and `next`; auto-updating installs follow `next`) that has no entries yet, or one version by hand;
2. builds 72 entries per version: interactive and `-p` × OAuth and API key × opus, sonnet and haiku, for Linux and macOS (bash, zsh) and Windows (Git Bash; PowerShell as the primary shell). The CPU architecture doesn't change the request (darwin-x64 and darwin-arm64 give identical entries);
3. builds the flag catalogues (below);
4. writes `index.json` with each entry's (and flag catalogue's) SHA-256;
5. signs every file with a **GitHub artifact attestation** (Sigstore, `actions/attest-build-provenance`).

## Account feature flags (`flag_sets/`, `entries/<version>/flags/`)
Claude Code picks some of its text by account feature flags, so a real session differs from the flag-free entry in a few places.
- `flag_sets/<version>.json` lists the **minimal flag sets** that change the text (flag names and values only). They are found offline from real accounts' flag snapshots by group testing (`generator/flags.py attribute`); the snapshots themselves are never published.
- For every entry, CI captures each flag set alone (same offline setup) and writes `entries/<version>/flags/<entry>`: each changed span's **position in the entry's template**, its line hashes, and the flags that produce it. It names the entry's SHA-256, and `index.json` lists its own, so it is signed with the entries.
- A verifier accepts a span as flag text only if it equals a fragment **at exactly that position**, and still shows it, collapsed and labeled by flag. A version without its own flag sets uses the newest older file: a stale set only means fewer spans are recognised.

## Checking an entry yourself
```sh
gh attestation verify entries/<version>/index.json --repo esteveste/claude-code-reference \
  --signer-workflow esteveste/claude-code-reference/.github/workflows/generate.yml --source-ref refs/heads/main
# reproduce: install the same release, regenerate, compare the variants (not the `source` block)
npm i -g @anthropic-ai/claude-code@<version>
python3 generator/generate.py entry --out /tmp/regen --auth oauth --shell zsh --model haiku --mode print
```

## What it does not cover (yet)
- **Plan-dependent text** (e.g. the Agent tool's guidance for a subscription plan) is not catalogued yet; a verifier shows it for review.
- **Other CLAUDE.md files:** only a root `CLAUDE.md` is modelled; `.claude/CLAUDE.md`, nested and parent-directory files are not.
- **Shell versions on macOS:** entries use the system `/bin/bash` (3.2) and `/bin/zsh`. Homebrew bash changes the Bash tool's description.
- **Windows without Git Bash** (`Shell: PowerShell`, the PowerShell tool only): no entries, since the runners always have Git for Windows. Such sessions get no reference, so everything is shown.
