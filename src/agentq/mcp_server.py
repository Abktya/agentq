"""Kuyruğu MCP araçları olarak sunar (stdio)."""
from mcp.server.fastmcp import FastMCP

from . import core

mcp = FastMCP("agentq")


@mcp.tool()
def agent_submit(agent: str, prompt: str, workdir: str, mode: str = "read", model: str = "",
                 timeout: int = core.DEFAULT_TIMEOUT, inplace: bool = False, base_ref: str = "") -> dict:
    """Send a task to a coding agent and return a job_id immediately.

    Call agent_info first to see which agents exist.
    mode "read" (default): inspect and report; file changes are discarded.
    mode "write": needs a git repository; changes are committed to a separate agent/... branch.
    inplace (read only): run in the real folder, to see uncommitted or ignored files.
    Agents otherwise see committed code only.
    """
    return core.submit(agent, prompt, workdir, mode, model or None, timeout, inplace, base_ref or None)


@mcp.tool()
def agent_status(job_id: str) -> dict:
    """Return the job state: queued, running, done, failed, timeout or cancelled."""
    return core.status(job_id)


@mcp.tool()
def agent_result(job_id: str, include_diff: bool = False) -> dict:
    """Return the agent's final message and, optionally, the full diff.

    An agent saying "done" is not proof. Read the diff and run the tests before you merge.
    """
    return core.result(job_id, include_diff)


@mcp.tool()
def agent_cancel(job_id: str) -> dict:
    """Stop a queued or running job."""
    return core.cancel(job_id)


@mcp.tool()
def agent_list(limit: int = 20) -> list[dict]:
    """List recent jobs, newest first."""
    return core.list_jobs(limit)


@mcp.tool()
def agent_cleanup(job_id: str, delete_branch: bool = False) -> dict:
    """Remove the worktree of a reviewed write job. The branch stays unless delete_branch is true."""
    return core.cleanup(job_id, delete_branch)


@mcp.tool()
def agent_info() -> dict:
    """Show the configured agents, which are installed, and the parallel limit."""
    return core.agents_info()


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
