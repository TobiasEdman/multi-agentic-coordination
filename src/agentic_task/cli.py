"""agentic-task — vendor-neutral CLI for multi-agent task claim/list/complete.

Plan: docs/specs/tier2_multi_agent.md §A.

The three subcommands implement the lock protocol from §A.1: claim a
``pending`` task by writing JSON + committing + pushing; if push fails
(non-fast-forward) another agent already claimed it — pull --rebase and
try a different task. Vendor-neutral: any runtime (Claude / Codex /
Mistral) can call this CLI via its Bash-equivalent tool.

Subcommand bodies are filled in over commits 2–4. This file (commit 1)
wires the typer entrypoint and stubs the three commands.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer

app = typer.Typer(
    name="agentic-task",
    help=(
        "Vendor-neutral CLI for the .agents/tasks/ task-claim protocol. "
        "Set AGENT_ID + AGENT_RUNTIME (claude|codex|mistral) before claim."
    ),
    no_args_is_help=True,
    add_completion=False,
)


@app.command()
def claim(
    repo: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help="Path to a git repo containing .agents/tasks/.",
    ),
) -> None:
    """Claim the first pending task in <repo>/.agents/tasks/.

    Writes status=claimed, claimed_by=$AGENT_ID, runtime=$AGENT_RUNTIME,
    claimed_at=now. Commits + pushes. On push failure (non-fast-forward),
    pulls --rebase and tries another pending task.
    """
    raise NotImplementedError("claim — implemented in commit 2")


@app.command(name="list")
def list_tasks(
    repo: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help="Path to a git repo containing .agents/tasks/.",
    ),
    status: Optional[str] = typer.Option(
        None,
        "--status",
        help="Filter to tasks with this status (pending|claimed|in_progress|completed|blocked|abandoned).",
    ),
) -> None:
    """List tasks in <repo>/.agents/tasks/ as a plain table."""
    raise NotImplementedError("list — implemented in commit 3")


@app.command()
def complete(
    repo: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help="Path to a git repo containing .agents/tasks/.",
    ),
    task_id: str = typer.Argument(..., help="4-digit task id, e.g. 0001."),
) -> None:
    """Mark <task_id> as completed in <repo>/.agents/tasks/."""
    raise NotImplementedError("complete — implemented in commit 4")


def main() -> None:
    """Console-script entrypoint. Wired via [project.scripts] in pyproject.toml."""
    app()


if __name__ == "__main__":
    main()
