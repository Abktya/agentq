# agentq

A small job queue that lets one lead agent delegate work to other coding agents, without letting them step on each other or on your main branch.

You talk to one agent, such as Claude. It sends tasks to Codex, Google Antigravity or any other command-line agent through MCP tools, then collects their answers and diffs. You review and merge.

I designed agentq for my own work and built it with Claude and Codex. This repository is a cleaned-up version of the queue I run on my server.

## How it works

1. The lead agent calls `agent_submit` and gets a job ID back immediately.
2. The job waits for a free slot. By default, three jobs run at once.
3. The agent works in its own git worktree, not in your checkout.
4. The lead agent reads the result and the diff, and you decide what to merge.

| | Read (default) | Write |
|---|---|---|
| Where it runs | Temporary worktree | Its own worktree and `agent/...` branch |
| File changes | Discarded, and reported | Committed to that branch |
| Your current branch | Not changed | Not changed |

## Design choices

- **Read-only is the default.** Most delegated work is review or investigation, so editing has to be asked for.
- **"Done" is not proof.** The tool description tells the lead agent to read the diff and run the tests. agentq never merges.
- **Every job has a time limit.** A stalled agent is stopped and marked `timeout`.
- **Failures are recorded.** Each job keeps its prompt, raw output, exit code and diff on disk.
- **Some secrets are held back.** Environment variables matching `AGENTQ_SCRUB_ENV` are not passed to agents.

## Install

You need Linux, macOS or Windows, Python 3.10+, git, and at least one agent CLI that is already signed in.

```bash
git clone https://github.com/Abktya/agentq
cd agentq
pip install .
agentq agents
```

Install from this repository, not with `pip install agentq`. That name on PyPI belongs to an unrelated project.

Add it to Claude Code:

```bash
claude mcp add agentq -- agentq-mcp
```

## Use it from the terminal

```bash
agentq submit codex ~/code/shop "Review the payment module for race conditions"
agentq submit codex ~/code/shop "Add tests for refunds" --write
agentq result <job_id> --diff

git merge agent/codex-<job_id>
agentq cleanup <job_id> --delete-branch
```

## Add your own agent

Point `AGENTQ_CONFIG` at a JSON file. [examples/agents.json](examples/agents.json) shows a Codex wrapper for a cheaper model and a generic command. The placeholders `{prompt}`, `{model}`, `{cwd}` and `{output}` must each be a whole argument. Leave `{prompt}` out to send the prompt on standard input.

| Variable | Default | Purpose |
|---|---|---|
| `AGENTQ_HOME` | `~/.agentq` | Job records and worktrees |
| `AGENTQ_ALLOWED_ROOTS` | Your home folder | Folders agents may be started in, separated by `:` (`;` on Windows) |
| `AGENTQ_MAX_PARALLEL` | `3` | Jobs running at once |
| `AGENTQ_SCRUB_ENV` | `MCP_*,AUTH0_*,TOKEN` | Environment variables to hold back |
| `AGENTQ_LAUNCHER` | `auto` | `popen` turns off `systemd-run` on Linux |

On Linux, jobs start through `systemd-run --user` when it is available, so they survive a restart of the MCP server. They then see your systemd user environment, not your shell's. If an agent needs an API key from the shell, set `AGENTQ_LAUNCHER=popen`.

On Windows, use PowerShell or any terminal; the commands are the same. Agents installed as `.cmd` files, which is how npm installs them, must read the prompt from standard input. agentq does this for Codex. It refuses to put a prompt on a batch file's command line, because `cmd.exe` would interpret characters such as `&` and `%`.

## Limits

- **A worktree is not a security sandbox.** It keeps edits apart, but it does not stop a hostile process from reading other files or using the network. Each agent's own sandbox does that job. Antigravity runs with its permission prompts turned off, because nobody is there to answer them.
- Read-only depends on the agent respecting it. With `--inplace` there is no worktree to discard.
- Prompts and outputs are stored as plain text in `AGENTQ_HOME`.
- Agents see committed code only, unless you use `--inplace`.

## Tests

```bash
pip install -e ".[dev]"
pytest
```

The tests use real git repositories and processes with a fake agent, so they need no API keys.

## License

Apache-2.0
