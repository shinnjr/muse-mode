"""Host-side wrapper guaranteeing atomic .done.json receipts after command execution."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from .config import get_config
from .dispatcher import PRIORITY_DIRS, ensure_dirs, write_done_receipt


def _git_changed_files(workspace: Path) -> list[str]:
    try:
        proc = subprocess.run(["git", "-C", str(workspace), "status", "--porcelain"], check=False, capture_output=True, text=True, timeout=3)
        if proc.returncode != 0:
            return []
        out: list[str] = []
        for line in proc.stdout.splitlines():
            clean = line.strip()
            if clean:
                parts = clean.split(maxsplit=1)
                if len(parts) == 2:
                    out.append(parts[1])
        return out[:50]
    except (OSError, subprocess.SubprocessError):
        return []


def run_ticket_command(*, job_id: str, command: list[str], workspace: Path, queue_root: Path | None = None) -> tuple[int, dict]:
    root = ensure_dirs(queue_root or get_config().queue_root)
    in_prog = root / "in_progress" / f"{job_id}.md"
    if not in_prog.is_file():
        for cand in (root / "inbox" / f"{job_id}.md", *(root / "inbox" / pd / f"{job_id}.md" for pd in PRIORITY_DIRS.values())):
            if cand.is_file():
                cand.replace(in_prog)
                break
    proc = subprocess.run(command, cwd=str(workspace), check=False, capture_output=True, text=True)
    ok = proc.returncode == 0
    tail = (proc.stdout if ok else (proc.stderr or proc.stdout)).strip()
    if len(tail) > 400:
        tail = tail[-400:]
    summary = tail or (f"Command exited {proc.returncode}" if not ok else "Completed cleanly.")
    receipt = write_done_receipt(
        job_id=job_id,
        status="ok" if ok else "error",
        summary=summary,
        files_changed=_git_changed_files(workspace),
        commands_run=[" ".join(command)],
        tests_passed=ok,
        queue_root=root,
    )
    return int(proc.returncode), receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Execute a command for a ticket and write an atomic receipt.")
    parser.add_argument("job_id")
    parser.add_argument("--workspace", default=os.getcwd())
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("Error: provide command after --", file=sys.stderr)
        return 2
    rc, receipt = run_ticket_command(job_id=args.job_id, command=cmd, workspace=Path(args.workspace).expanduser().resolve())
    print(json.dumps(receipt, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
