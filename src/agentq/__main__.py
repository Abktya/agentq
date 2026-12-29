"""Command-line interface."""
import argparse
import json
import sys

from . import core


def main() -> None:
    if len(sys.argv) == 3 and sys.argv[1] == "_run":  # internal: background runner
        core.run_job(sys.argv[2])
        return
    for stream in (sys.stdout, sys.stderr):  # Windows consoles may not default to UTF-8
        stream.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(prog="agentq", description="Isolated job queue for coding agents")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("submit", help="queue a job")
    s.add_argument("agent")
    s.add_argument("workdir")
    s.add_argument("prompt")
    s.add_argument("--write", action="store_true", help="let the agent edit files on its own branch")
    s.add_argument("--model")
    s.add_argument("--timeout", type=int, default=core.DEFAULT_TIMEOUT)
    s.add_argument("--base", help="branch or commit to start from (default: HEAD)")
    s.add_argument("--inplace", action="store_true", help="read-only job in the real folder, without a worktree")
    for name in ("status", "result", "cancel", "cleanup"):
        c = sub.add_parser(name)
        c.add_argument("job_id")
        if name == "result":
            c.add_argument("--diff", action="store_true")
        if name == "cleanup":
            c.add_argument("--delete-branch", action="store_true")
    sub.add_parser("list").add_argument("limit", nargs="?", type=int, default=20)
    sub.add_parser("agents")
    a = p.parse_args()
    try:
        out = {
            "submit": lambda: core.submit(a.agent, a.prompt, a.workdir, "write" if a.write else "read",
                                          a.model, a.timeout, a.inplace, a.base),
            "status": lambda: core.status(a.job_id),
            "result": lambda: core.result(a.job_id, a.diff),
            "cancel": lambda: core.cancel(a.job_id),
            "cleanup": lambda: core.cleanup(a.job_id, a.delete_branch),
            "list": lambda: core.list_jobs(a.limit),
            "agents": core.agents_info,
        }[a.cmd]()
    except (ValueError, RuntimeError) as e:
        sys.exit(f"agentq: {e}")
    print(json.dumps(out, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
