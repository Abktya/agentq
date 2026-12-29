"""End-to-end tests: real git repository, real processes, fake agent."""
import importlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agentq import _os

FAKE = str(Path(__file__).with_name("fake_agent.py"))


def git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def env(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    args = [FAKE, "{output}", "{prompt}"]
    cfg = tmp_path / "agents.json"
    cfg.write_text(json.dumps({"agents": {"fake": {"bin": sys.executable, "read_args": args, "write_args": args},
                                         "piped": {"bin": sys.executable, "read_args": args[:2]}}}))
    for k, v in {"AGENTQ_HOME": tmp_path / "q", "AGENTQ_CONFIG": cfg, "AGENTQ_ALLOWED_ROOTS": tmp_path,
                 "AGENTQ_MAX_PARALLEL": 2, "AGENTQ_LAUNCHER": "popen", "AGENTQ_POLL_SECONDS": 0.1,
                 "MCP_SECRET": "leak"}.items():
        monkeypatch.setenv(k, str(v))
    from agentq import core
    return importlib.reload(core), repo


def wait(core, job_id, states=("done", "failed", "timeout"), limit=20):
    end = time.time() + limit
    while time.time() < end:
        m = core.status(job_id)
        if m["status"] in states and (states == ("running",) or m.get("finished")):
            return m
        time.sleep(0.05)
    raise AssertionError(f"timed out: {core.status(job_id)}")


def settle(core, pid):
    """Wait until the runner has finished cleaning up."""
    end = time.time() + 15
    while _os.pid_alive(pid) and time.time() < end:
        time.sleep(0.05)
        if hasattr(os, "WNOHANG"):
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass


def test_write_stays_on_its_own_branch(env):
    core, repo = env
    before = git(repo, "rev-parse", "main")
    m = wait(core, core.submit("fake", "EDIT", str(repo), "write")["job_id"])
    assert m["status"] == "done"
    assert git(repo, "rev-parse", "main") == before and not (repo / "new.txt").exists()
    assert git(repo, "show", f"{m['branch']}:new.txt") == "hello"
    assert "+hello" in core.result(m["job_id"], include_diff=True)["diff"]
    core.cleanup(m["job_id"], delete_branch=True)
    assert "agent/" not in git(repo, "branch")


def test_agent_own_commit_is_still_reported(env):
    core, repo = env
    m = wait(core, core.submit("fake", "EDIT COMMIT", str(repo), "write")["job_id"])
    assert m["commit"] and "+hello" in core.result(m["job_id"], True)["diff"]


def test_read_job_changes_are_discarded(env):
    core, repo = env
    m = wait(core, core.submit("fake", "EDIT", str(repo))["job_id"])
    settle(core, m["pid"])
    assert "discarded" in m["warning"] and not (repo / "new.txt").exists()
    assert len(git(repo, "worktree", "list").splitlines()) == 1


def test_secrets_are_scrubbed_and_prompt_is_marked(env):
    core, repo = env
    m = wait(core, core.submit("fake", "hi", str(repo))["job_id"])
    assert core.result(m["job_id"])["result"] == "secret=None readonly=True last=hi"


@pytest.mark.parametrize("agent", ["fake", "piped"])
def test_special_characters_reach_the_agent(env, agent):
    core, repo = env
    text = 'şğı "quoted" & echo %PATH% $HOME `x` \\'
    m = wait(core, core.submit(agent, "first line\n" + text, str(repo))["job_id"])
    assert core.result(m["job_id"])["result"].endswith("last=" + text)


def test_batch_files_never_receive_the_prompt_as_an_argument(env, monkeypatch):
    core, _ = env
    monkeypatch.setattr(core._os, "WINDOWS", True)
    core._require_real_exe("agent.exe")
    with pytest.raises(ValueError):
        core._require_real_exe("C:/tools/agent.CMD")


def test_timeout_stops_child_processes_too(env):
    core, repo = env
    m = wait(core, core.submit("fake", "SPAWN SLEEP", str(repo), timeout=3)["job_id"])
    child = int((core.JOBS / m["job_id"] / "last_message.txt.child").read_text())
    end = time.time() + 5
    while _os.pid_alive(child) and time.time() < end:
        time.sleep(0.1)
    assert m["status"] == "timeout" and not _os.pid_alive(child)


def test_failure_and_timeout(env):
    core, repo = env
    assert wait(core, core.submit("fake", "FAIL", str(repo))["job_id"])["exit_code"] == 3
    assert wait(core, core.submit("fake", "SLEEP", str(repo), timeout=1)["job_id"])["status"] == "timeout"


def test_parallel_limit(env):
    core, repo = env
    ids = [core.submit("fake", "SLEEP SHORT", str(repo))["job_id"] for _ in range(5)]
    peak, end = 0, time.time() + 30
    while time.time() < end:
        states = [core.status(i)["status"] for i in ids]
        peak = max(peak, states.count("running"))
        if all(s == "done" for s in states):
            break
        time.sleep(0.03)
    assert peak == 2 and all(core.status(i)["status"] == "done" for i in ids)


def test_cancel_running_job(env):
    core, repo = env
    j = core.submit("fake", "SLEEP", str(repo))["job_id"]
    m = wait(core, j, ("running",))
    while not core.status(j).get("child_pid"):
        time.sleep(0.05)
    core.cancel(j)
    settle(core, m["pid"])
    assert core.status(j)["status"] == "cancelled"
    assert len(git(repo, "worktree", "list").splitlines()) == 1


@pytest.mark.parametrize("kw", [
    {"agent": "nope"}, {"mode": "admin"}, {"workdir": "/"}, {"prompt": " "}, {"mode": "write", "inplace": True}])
def test_bad_input_is_rejected(env, kw):
    core, repo = env
    with pytest.raises(ValueError):
        core.submit(**{"agent": "fake", "prompt": "x", "workdir": str(repo), **kw})


def test_job_id_cannot_escape(env):
    with pytest.raises(ValueError):
        env[0].status("../x")


def test_mcp_tools_are_registered():
    pytest.importorskip("mcp")
    import asyncio

    from agentq.mcp_server import mcp
    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert names == {"agent_submit", "agent_status", "agent_result", "agent_cancel",
                     "agent_list", "agent_cleanup", "agent_info"}
