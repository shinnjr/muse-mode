"""Lightweight background queue drainer honoring kill switch, pause, and user idle."""

from __future__ import annotations

import os
from pathlib import Path

from .config import get_config
from .dispatcher import (
    active_submitted_leases,
    drain_next_ticket,
    expire_stale_in_progress,
    get_muse_mode_status,
    get_pause_status,
)

PRIORITY_SUBDIRS = ("p0_interactive", "p1_repair", "p2_bulk")


def has_pending_tickets(queue_root: Path | None = None) -> bool:
    root = queue_root or get_config().queue_root
    dirs = [root / "inbox" / d for d in PRIORITY_SUBDIRS] + [root / "inbox"]
    for folder in dirs:
        try:
            with os.scandir(folder) as it:
                for entry in it:
                    if entry.name.endswith(".md") and entry.is_file():
                        return True
        except OSError:
            continue
    return False


def drain_once(queue_root: Path | None = None) -> int:
    if not get_muse_mode_status().get("enabled"):
        return 0
    if get_pause_status().get("paused"):
        return 0
    root = queue_root or get_config().queue_root
    if not has_pending_tickets(root):
        return 0
    expire_stale_in_progress(root)
    if any((root / "in_progress").glob("*.md")) or active_submitted_leases(root):
        return 0
    rc, payload = drain_next_ticket(dry_run=False, queue_root=root)
    state = str(payload.get("state") or "")
    if state in {"queue_empty", "busy_in_progress", "paused_screen_locked", "paused_user_active", "muse_paused", "muse_mode_off"}:
        return 0
    return rc


def main() -> int:
    return drain_once()


if __name__ == "__main__":
    raise SystemExit(main())
