"""
Asynchronous job queue for coding agents.

- Each job runs in its own process; state and results are written to files.
- read  : runs in a detached git worktree; any changes are discarded.
- write : own branch and worktree; changes are committed to that branch only.
- At most MAX_PARALLEL jobs run at once; the rest wait in the queue.
"""
from __future__ import annotations

import fnmatch
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import _os

HOME = Path.home()
BASE = Path(os.environ.get("AGENTQ_HOME", HOME / ".agentq")).expanduser().resolve()
JOBS = BASE / "jobs"
WORKTREES = BASE / "worktrees"
# Folders agents may be started in, separated by ":" (";" on Windows)
ALLOWED_ROOTS = [Path(p).expanduser().resolve()
                 for p in os.environ.get("AGENTQ_ALLOWED_ROOTS", str(HOME)).split(os.pathsep) if p.strip()]
MAX_PARALLEL = max(1, int(os.environ.get("AGENTQ_MAX_PARALLEL", "3")))
DEFAULT_TIMEOUT = 1800
MAX_TIMEOUT = 7200
MAX_RESULT_CHARS = 60_000
POLL_S = float(os.environ.get("AGENTQ_POLL_SECONDS", "2"))

MAX_PARSE_BYTES = 20_000_000

# Patterns of environment variables that are not passed to agents
SCRUB_ENV = [p.strip() for p in os.environ.get(
    "AGENTQ_SCRUB_ENV",
    "MCP_*,AUTH0_*,*TOKEN*,*SECRET*,*PASSWORD*,*PASSWD*,*CREDENTIAL*,*_KEY,*_KEY_ID,*DATABASE_URL"
).split(",") if p.strip()]
# Exceptions: the keys each kind of agent needs for its own sign-in
KIND_ENV = {"codex": ("OPENAI_API_KEY", "CODEX_API_KEY"), "antigravity": ("GEMINI_API_KEY", "GOOGLE_API_KEY")}

# Cache and temporary files that must not end up in a commit
_JUNK_PATHSPECS = [f":(exclude,glob){g}" for g in (
    "**/__pycache__/**", "**/*.pyc", "**/.pytest_cache/**", "**/.DS_Store",
    "**/node_modules/**", "**/.mypy_cache/**", "**/.ruff_cache/**")]

READ_ONLY_PREFIX = (
    "[READ-ONLY TASK] Do not modify, create or delete any file, and do not commit or push. "
    "Only inspect and report.\n\n")

NO_SHELL_PREFIX = (
    "Shell commands are not available in this session. Use only your built-in file tools to list, read, "
    "search and edit files.\n\n")

BUILTIN_AGENTS = {
    "codex": {"kind": "codex", "bin": "codex", "default_model": None,
              "desc": "OpenAI Codex CLI"},
    "antigravity": {"kind": "antigravity", "bin": "agy", "default_model": None,
                    "desc": "Google Antigravity CLI"},
}


def _load_agents() -> dict:
    """Merge the built-in agents with those in AGENTQ_CONFIG, if set."""
    agents = {k: dict(v) for k, v in BUILTIN_AGENTS.items()}
    path = os.environ.get("AGENTQ_CONFIG")
    if path:
        for name, spec in json.loads(Path(path).expanduser().read_text(encoding="utf-8"))["agents"].items():
            if not name.replace("-", "").replace("_", "").isalnum():
                raise ValueError(f"Invalid agent name: {name}")
            merged = {"kind": "command", "default_model": None, "desc": "", **spec}
            if merged["kind"] not in ("codex", "antigravity", "command"):
                raise ValueError(f"Unknown agent kind: {merged['kind']}")
            agents[name] = merged
    return agents


AGENTS = _load_agents()


# --- Helpers ---------------------------------------------------------------
def _find_bin(name: str) -> str | None:
    p = Path(name).expanduser()
    if p.is_absolute():
        return str(p) if os.access(p, os.X_OK) else None
    return shutil.which(name, path=_agent_path())


def _agent_path() -> str:
    path = os.environ.get("PATH", os.defpath)
    if _os.WINDOWS:
        return path
    return f"{HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:{path}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _job_dir(job_id: str) -> Path:
    if not job_id or "/" in job_id or ".." in job_id:
        raise ValueError("Invalid job_id")
    d = JOBS / job_id
    if not d.is_dir():
        raise ValueError(f"Job not found: {job_id}")
    return d


def _read_meta(d: Path) -> dict:
    return json.loads(_os.retry_sharing(lambda: (d / "meta.json").read_text(encoding="utf-8")))


def _write_meta(d: Path, meta: dict) -> None:
    # Atomic write, so nobody reads a half-written meta.json
    tmp = d / f"meta.json.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(meta, indent=1, ensure_ascii=False), encoding="utf-8")
    _os.retry_sharing(lambda: tmp.replace(d / "meta.json"))


def _update(d: Path, **kw) -> dict:
    # The runner and a client can write at the same time, so lock per job
    with _os.file_lock(d / ".lock"):
        meta = _read_meta(d)
        # A cancelled job keeps its status
        if meta.get("status") == "cancelled":
            kw.pop("status", None)
        meta.update(kw)
        _write_meta(d, meta)
        return meta


def _git(cwd: str | Path, *args: str, check: bool = True, strip: bool = True) -> str:
    # Bytes, not text mode: newline translation would corrupt patches of CRLF files
    long_paths = ["-c", "core.longpaths=true"] if _os.WINDOWS else []
    r = subprocess.run(["git", *long_paths, "-C", str(cwd), *args], capture_output=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {args[0]}: {r.stderr.decode('utf-8', 'replace').strip()}")
    out = r.stdout.decode("utf-8", "surrogateescape")
    return out.strip() if strip else out


def _git_root(path: Path) -> str | None:
    r = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], capture_output=True)
    return str(Path(r.stdout.decode("utf-8").strip()).resolve()) if r.returncode == 0 else None


def _jobs_before(queued_ns: int) -> int:
    """Count live jobs that are running, or that joined the queue earlier and are still waiting."""
    n = 0
    for d in JOBS.iterdir():
        try:
            m = _read_meta(d)
        except (OSError, ValueError):
            continue
        ahead = m["status"] == "running" or (m["status"] == "queued" and m.get("queued_ns", 0) < queued_ns)
        n += ahead and _os.pid_alive(m.get("pid"))
    return n


def _acquire_slot(d: Path) -> bool:
    """Mark the job as running once a slot is free. Return False if it was cancelled."""
    # The pid shows other jobs that this one is really waiting, not left over from a crash
    queued_ns = _update(d, pid=os.getpid())["queued_ns"]
    while True:
        # Count and claim under one lock, so two jobs cannot take the same slot
        with _os.file_lock(BASE / ".slots.lock"):
            if _read_meta(d)["status"] != "queued":
                return False
            if _jobs_before(queued_ns) < MAX_PARALLEL:
                return _update(d, status="running", started=_now(), started_ns=time.time_ns())["status"] == "running"
        time.sleep(POLL_S)


def _validate_workdir(workdir: str) -> Path:
    p = Path(workdir).expanduser().resolve()
    if not any(p == r or r in p.parents for r in ALLOWED_ROOTS):
        raise ValueError(f"workdir is outside AGENTQ_ALLOWED_ROOTS: {p}")
    if not p.is_dir():
        raise ValueError(f"Directory not found: {p}")
    return p


# --- Building commands and reading output ---------------------------------------
def _build_cmd(agent: str, model: str | None, mode: str, cwd: str, prompt: str, d: Path) -> tuple[list[str], str | None]:
    """Return the command and, when the prompt is not an argument, the text for its standard input."""
    spec = AGENTS[agent]
    binary = _find_bin(spec["bin"]) or spec["bin"]
    last = str(d / "last_message.txt")

    if spec["kind"] == "codex":
        cmd = [binary, "exec", "--skip-git-repo-check", "--json", "-C", cwd, "-o", last]
        cmd += (["--sandbox", "workspace-write", "-c", 'approval_policy="never"']
                if mode == "write" else ["--sandbox", "read-only"])
        cmd += ["-m", model] if model else []
        # npm installs Codex as a .cmd file on Windows; stdin keeps the prompt away from cmd.exe
        return (cmd + ["-"], prompt) if _os.WINDOWS else (cmd + [prompt], None)

    if spec["kind"] == "antigravity":
        # Headless runs deny whatever would need a permission prompt, such as shell commands.
        # The agent must be told, or it tries a command first and ends with an empty answer.
        # "skip_permissions" in the agent's config approves everything instead.
        cmd = [binary, "--sandbox", "--no-server", "--mode", "plan" if mode == "read" else "accept-edits",
               "--output-format", "json"]
        if spec.get("skip_permissions"):
            cmd.append("--dangerously-skip-permissions")
        else:
            prompt = NO_SHELL_PREFIX + prompt
        # --print takes a value, so it must stay last, directly before the prompt
        _require_real_exe(binary)
        return cmd + (["--model", model] if model else []) + ["--print", prompt], None

    values = {"{prompt}": prompt, "{model}": model or "", "{cwd}": cwd, "{output}": last}
    args = spec.get("write_args" if mode == "write" else "read_args")
    if args is None:
        raise ValueError(f"{agent} does not support mode '{mode}'")
    if "{prompt}" not in args:
        return [binary, *(values.get(a, a) for a in args)], prompt
    _require_real_exe(binary)
    return [binary, *(values.get(a, a) for a in args)], None


def _require_real_exe(binary: str) -> None:
    """Refuse to pass a prompt through cmd.exe, which would interpret characters such as & and %."""
    if _os.WINDOWS and binary.lower().endswith((".cmd", ".bat")):
        raise ValueError(f"{Path(binary).name} is a batch file. Use the .exe, or leave {{prompt}} out of the "
                         "arguments to send the prompt on standard input.")


def _tail(path: Path, limit: int) -> str:
    """Read at most the last `limit` bytes of a text file."""
    if not path.exists():
        return ""
    with open(path, "rb") as f:
        f.seek(max(0, path.stat().st_size - limit))
        return f.read(limit).decode("utf-8", "replace")


def _agent_env(agent: str) -> dict:
    """The environment for an agent, without credentials it has no use for."""
    spec = AGENTS[agent]
    allowed = {*KIND_ENV.get(spec["kind"], ()), *spec.get("env", ())}
    env = {k: v for k, v in os.environ.items()
           if k in allowed or not any(fnmatch.fnmatchcase(k.upper(), p.upper()) for p in SCRUB_ENV)}
    env["PATH"] = _agent_path()
    return env


def _parse_output(agent: str, d: Path) -> tuple[str, dict, bool]:
    """Extract the final message, the token usage if reported, and whether the agent was blocked."""
    blocked = False
    # Bounded reads: a noisy agent can write a log larger than memory
    raw = _tail(d / "output.log", MAX_PARSE_BYTES)
    text = _tail(d / "last_message.txt", MAX_PARSE_BYTES)
    usage: dict = {}
    if AGENTS[agent]["kind"] == "codex":
        for line in raw.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict) and isinstance(ev.get("usage"), dict):
                usage = ev["usage"]
    elif AGENTS[agent]["kind"] == "antigravity":
        try:
            j = json.loads(raw[raw.index("{"):])
            text, usage = j.get("response", ""), j.get("usage") or {}
            if j.get("status") not in (None, "SUCCESS"):
                text = f"[status={j['status']}]\n{text}"
            if j.get("denied_actions"):
                blocked = not text.strip()
                names = ", ".join(sorted({str(a.get("action")) for a in j["denied_actions"]}))
                text = f"[denied without permission: {names}]\n{text}"
        except ValueError:
            pass
    return text or raw[-8000:], usage, blocked


# --- Runner (background process) -------------------------------------------
def _stop(proc: subprocess.Popen) -> None:
    for force in (False, True):
        _os.kill_tree(proc.pid, force)
        try:
            proc.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            continue


def run_job(job_id: str) -> None:
    d = _job_dir(job_id)
    if not _acquire_slot(d):
        return
    meta = _read_meta(d)
    cwd, wt, root = meta["workdir"], None, meta.get("git_root")
    try:
        if root and not meta["inplace"]:
            WORKTREES.mkdir(parents=True, exist_ok=True)
            wt = WORKTREES / job_id
            branch = ["-b", meta["branch"]] if meta["mode"] == "write" else ["--detach"]
            _git(root, "worktree", "add", *branch, str(wt), meta["base_ref"])
            cwd = str(wt / os.path.relpath(meta["workdir"], root))
            _update(d, worktree=str(wt))

        prompt = (d / "prompt.txt").read_text(encoding="utf-8")
        if meta["mode"] == "read":
            prompt = READ_ONLY_PREFIX + prompt
        cmd, stdin_text = _build_cmd(meta["agent"], meta["model"], meta["mode"], cwd, prompt, d)

        t0, timed_out = time.time(), False
        # A file, not a pipe, so an agent that ignores its input cannot block the runner
        (d / "stdin.txt").write_text(stdin_text or "", encoding="utf-8")
        with open(d / "output.log", "wb") as out, open(d / "stdin.txt", "rb") as stdin:
            proc = subprocess.Popen(cmd, cwd=cwd, stdin=stdin, stdout=out, stderr=subprocess.STDOUT,
                                    env=_agent_env(meta["agent"]), **_os.agent_popen_args())
            if _update(d, child_pid=proc.pid)["status"] == "cancelled":
                _stop(proc)
            try:
                rc = proc.wait(timeout=meta["timeout"])
            except subprocess.TimeoutExpired:
                _stop(proc)
                rc, timed_out = -9, True

        text, usage, blocked = _parse_output(meta["agent"], d)
        (d / "result.txt").write_text(text, encoding="utf-8")
        finished = rc == 0 and not timed_out and not blocked and _read_meta(d)["status"] != "cancelled"
        extra = _collect_changes(d, meta, wt, finished) if wt else {}
        _update(d, status="timeout" if timed_out else "done" if rc == 0 and not blocked else "failed",
                exit_code=rc, finished=_now(), duration_s=round(time.time() - t0, 1), usage=usage, **extra)
    except Exception as e:  # record every failure on the job
        _update(d, status="failed", error=f"{type(e).__name__}: {e}", finished=_now())
    finally:
        if wt and meta["mode"] == "read":
            _git(root, "worktree", "remove", "--force", str(wt), check=False)
            _update(d, worktree=None)


def _collect_changes(d: Path, meta: dict, wt: Path, finished: bool) -> dict:
    """Save the worktree's changes; commit them to the agent's branch only if a write job finished."""
    _git(wt, "add", "-A", "--", ".", *_JUNK_PATHSPECS)
    # The agent may have committed by itself, so always diff against the starting point.
    # git writes the patch to disk itself, so a huge one never passes through memory.
    patch = d / "diff.patch"
    _git(wt, "diff", "--cached", f"--output={patch}", meta["base_ref"])
    out = {"diff_stat": _git(wt, "diff", "--cached", "--stat", meta["base_ref"])}
    if not patch.stat().st_size:
        patch.unlink()
        return out
    if meta["mode"] == "read":
        return out | {"warning": "The agent changed files in a read-only job. Changes were discarded (see diff.patch)."}
    if _git(wt, "diff", "--cached", "--name-only"):
        if finished:
            _git(wt, "-c", "user.name=agentq", "-c", "user.email=agentq@localhost", "-c", "commit.gpgsign=false",
                 "commit", "-q", "--no-verify", "-m", f"agentq {meta['agent']} {meta['job_id']}: {meta['title']}")
        else:
            out["warning"] = ("The job did not finish, so its changes were not committed. "
                              "They are in the worktree until cleanup, and in diff.patch.")
    head = _git(wt, "rev-parse", "HEAD")
    return out | ({"commit": head} if head != meta["base_ref"] else {})


# --- Public API ------------------------------------------------------------
def submit(agent: str, prompt: str, workdir: str, mode: str = "read", model: str | None = None,
           timeout: int = DEFAULT_TIMEOUT, inplace: bool = False, base_ref: str | None = None) -> dict:
    """Queue a job and return its record immediately."""
    if agent not in AGENTS:
        raise ValueError(f"Unknown agent: {agent}. Available: {', '.join(AGENTS)}")
    if not _find_bin(AGENTS[agent]["bin"]):
        raise ValueError(f"{agent} is not installed on this machine")
    if mode not in ("read", "write"):
        raise ValueError("mode must be 'read' or 'write'")
    if not prompt.strip() or len(prompt) > 50_000:
        raise ValueError("prompt must contain 1 to 50000 characters")
    wd = _validate_workdir(workdir)
    root = _git_root(wd)
    if mode == "write" and (not root or inplace):
        raise ValueError("write mode needs a git repository and cannot run in place")

    job_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    meta = {
        "job_id": job_id, "agent": agent, "model": model or AGENTS[agent]["default_model"], "mode": mode,
        "workdir": str(wd), "git_root": root, "inplace": bool(inplace),
        "title": prompt.strip().splitlines()[0][:80],
        "timeout": max(1, min(int(timeout), MAX_TIMEOUT)), "status": "queued", "created": _now(),
        "queued_ns": time.time_ns(),
    }
    if root and not inplace:
        meta["base_ref"] = _git(root, "rev-parse", "--verify", "--end-of-options", f"{base_ref or 'HEAD'}^{{commit}}")
        if _git(root, "status", "--porcelain"):
            meta["note"] = "The repository has uncommitted changes. The agent only sees committed code."
    if mode == "write":
        meta["branch"] = f"agent/{agent}-{job_id}"
    d = JOBS / job_id
    d.mkdir(parents=True, mode=0o700)
    (d / "prompt.txt").write_text(prompt, encoding="utf-8")
    _write_meta(d, meta)
    return _spawn_runner(job_id, d)


def _spawn_runner(job_id: str, d: Path) -> dict:
    """On Linux, try a separate systemd unit so the job survives an MCP server restart."""
    runner = [sys.executable, "-m", "agentq", "_run", job_id]
    if (os.environ.get("AGENTQ_LAUNCHER", "auto") == "auto"
            and sys.platform.startswith("linux") and shutil.which("systemd-run")):
        keep = [f"--setenv={k}={v}" for k, v in os.environ.items()
                if k.startswith("AGENTQ_") or k in ("PATH", "PYTHONPATH")]
        r = subprocess.run(["systemd-run", "--user", "--collect", "--quiet", "-u", f"agentq-{job_id}", *keep, *runner],
                           env=dict(os.environ, XDG_RUNTIME_DIR=f"/run/user/{os.getuid()}"),
                           capture_output=True, text=True)
        if r.returncode == 0:
            return _update(d, launcher="systemd-run")
    with open(d / "runner.err", "wb") as err:
        _os.spawn_detached(runner, err)
    return _update(d, launcher="popen")


def status(job_id: str) -> dict:
    d = _job_dir(job_id)
    m = _read_meta(d)
    if m["status"] in ("queued", "running") and m.get("pid") and not _os.pid_alive(m["pid"]):
        m = _read_meta(d)  # the job may have finished in the meantime
        if m["status"] in ("queued", "running"):
            m = _update(d, status="failed", error="The runner process ended unexpectedly", finished=_now())
    return m


def result(job_id: str, include_diff: bool = False) -> dict:
    d = _job_dir(job_id)
    out: dict = {"meta": status(job_id)}
    files = [("result", "result.txt")] + ([("diff", "diff.patch")] if include_diff else [])
    for key, name in files:
        if (d / name).exists():
            with open(d / name, encoding="utf-8", errors="replace") as f:
                t = f.read(MAX_RESULT_CHARS + 1)
            out[key] = t if len(t) <= MAX_RESULT_CHARS else t[:MAX_RESULT_CHARS] + "\n...[truncated]"
    return out


def cancel(job_id: str) -> dict:
    d = _job_dir(job_id)
    if status(job_id)["status"] not in ("queued", "running"):
        return _read_meta(d)
    m = _update(d, status="cancelled", finished=_now())
    # Stop only the agent; the runner does its own cleanup
    if _os.pid_alive(m.get("child_pid")):
        _os.kill_tree(m["child_pid"])
    return m


def cleanup(job_id: str, delete_branch: bool = False) -> dict:
    """Remove the worktree of a reviewed write job; the branch stays by default."""
    d = _job_dir(job_id)
    m = status(job_id)
    if m["status"] in ("queued", "running") or (m["status"] == "cancelled" and _os.pid_alive(m.get("pid"))):
        raise ValueError("The job is still active. Cancel it or wait for it to stop.")
    if m.get("worktree") and Path(m["worktree"]).exists():
        _git(m["git_root"], "worktree", "remove", "--force", m["worktree"])
    m = _update(d, worktree=None)
    if delete_branch and m.get("branch") and not m.get("branch_deleted"):
        _git(m["git_root"], "worktree", "prune")
        if _git(m["git_root"], "branch", "--list", m["branch"]):
            _git(m["git_root"], "branch", "-D", m["branch"])  # raises if git refuses
        m = _update(d, branch_deleted=True)
    return m


def list_jobs(limit: int = 20) -> list[dict]:
    keys = ("job_id", "agent", "model", "mode", "status", "title", "duration_s")
    dirs = sorted(JOBS.iterdir(), reverse=True)[:limit] if JOBS.exists() else []
    return [{k: m.get(k) for k in keys} for m in (status(d.name) for d in dirs)]


def agents_info() -> dict:
    return {"max_parallel": MAX_PARALLEL, "agents": {
        k: {"desc": v["desc"], "default_model": v["default_model"], "available": bool(_find_bin(v["bin"]))}
        for k, v in AGENTS.items()}}
