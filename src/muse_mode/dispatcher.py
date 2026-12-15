"""Priority-queued macOS desktop AI bridge (dispatcher, kill switch, idle protection, receipts)."""

from __future__ import annotations

import argparse
import fcntl
import getpass
import json
import os
import plistlib
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import MuseConfig, get_config

PRIORITY_DIRS = {
    "p0": "p0_interactive",
    "p1": "p1_repair",
    "p2": "p2_bulk",
}
PRIORITY_ORDER = ("p0", "p1", "p2")
DISPATCH_MODES = ("raw", "recon", "build", "fix", "audit", "ship")
MIN_SUBMIT_GAP_SECONDS = 2.5
SUBMIT_LEASE_SECONDS = 180.0
IN_PROGRESS_STALE_SECONDS = float(os.environ.get("MUSE_IN_PROGRESS_STALE_SECONDS", "5400"))
MAX_RECEIPT_SUMMARY_CHARS = 1600

TAILSCALE_BINS = (
    Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale"),
    Path("/opt/homebrew/bin/tailscale"),
    Path("/usr/local/bin/tailscale"),
)

MODE_CONTRACTS: dict[str, str] = {
    "recon": (
        "Read-only inspection only. Do NOT modify files. Return a concise <=50-line brief in `summary` "
        "with exact file paths, line ranges, schemas, and recommended edit plan."
    ),
    "build": "Implement cleanly, run real lint and tests, and keep changes surgical.",
    "fix": "Prove root cause first from real code or logs, apply the minimal fix, and add or run a test.",
    "audit": "Independent read-only verification of code, data, and diff. Return exact pass/fail checks.",
    "ship": "Implement, lint, test, commit only changed files cleanly, and verify live behavior.",
}


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(text: str, max_len: int = 36) -> str:
    clean = re.sub(r"[^a-zA-Z0-9]+", "_", (text or "").strip().lower()).strip("_")
    return (clean or "job")[:max_len]


def ensure_dirs(queue_root: Path | None = None) -> Path:
    root = queue_root or get_config().queue_root
    for pdir in PRIORITY_DIRS.values():
        (root / "inbox" / pdir).mkdir(parents=True, exist_ok=True)
    for sub in ("in_progress", "done", "failed", "cancelled", "attempts", "logs", "submitted_leases"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


def _resolve_flag(flag_path: Path | None = None, cfg: MuseConfig | None = None) -> Path:
    if flag_path is not None:
        return flag_path
    return (cfg or get_config()).flag_path


def _resolve_pause_path(flag_path: Path | None = None, cfg: MuseConfig | None = None) -> Path:
    return _resolve_flag(flag_path, cfg).parent / "muse_pause.json"


def parse_duration_seconds(duration: str) -> float:
    raw = (duration or "30m").strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", raw)
    if not m:
        raise ValueError(f"Invalid duration '{duration}'. Use formats like 30m, 2h, 90s.")
    val = float(m.group(1))
    unit = m.group(2) or "m"
    mult = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}[unit]
    secs = val * mult
    if secs <= 0:
        raise ValueError("Duration must be greater than 0.")
    return secs


def get_muse_mode_status(flag_path: Path | None = None) -> dict[str, Any]:
    resolved = _resolve_flag(flag_path)
    if not resolved.is_file():
        return {"enabled": False, "flag_path": str(resolved), "updated_at": None, "reason": None}
    data: dict[str, Any] = {}
    try:
        parsed = json.loads(resolved.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            data = parsed
    except (OSError, json.JSONDecodeError):
        data = {}
    return {
        "enabled": True,
        "flag_path": str(resolved),
        "updated_at": data.get("updated_at"),
        "reason": data.get("reason"),
    }


def get_pause_status(flag_path: Path | None = None, *, now_ts: float | None = None) -> dict[str, Any]:
    pause_path = _resolve_pause_path(flag_path)
    now = time.time() if now_ts is None else float(now_ts)
    if not pause_path.is_file():
        return {"paused": False, "paused_until_ts": None, "paused_until": None, "remaining_sec": 0, "reason": None}
    try:
        data = json.loads(pause_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            pause_path.unlink(missing_ok=True)
            return {"paused": False, "paused_until_ts": None, "paused_until": None, "remaining_sec": 0, "reason": None}
        until_ts = float(data.get("paused_until_ts") or 0.0)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        pause_path.unlink(missing_ok=True)
        return {"paused": False, "paused_until_ts": None, "paused_until": None, "remaining_sec": 0, "reason": None}
    remaining = until_ts - now
    if remaining <= 0:
        pause_path.unlink(missing_ok=True)
        return {"paused": False, "paused_until_ts": None, "paused_until": None, "remaining_sec": 0, "reason": None}
    return {
        "paused": True,
        "paused_until_ts": until_ts,
        "paused_until": data.get("paused_until"),
        "remaining_sec": round(remaining),
        "reason": data.get("reason"),
    }


def clear_muse_pause(flag_path: Path | None = None) -> dict[str, Any]:
    _resolve_pause_path(flag_path).unlink(missing_ok=True)
    return get_pause_status(flag_path=flag_path)


def set_muse_pause(
    duration: str = "30m",
    *,
    reason: str = "",
    flag_path: Path | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    secs = parse_duration_seconds(duration)
    now = time.time() if now_ts is None else float(now_ts)
    until_ts = now + secs
    until_iso = datetime.fromtimestamp(until_ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    pause_path = _resolve_pause_path(flag_path)
    pause_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "paused_until_ts": until_ts,
        "paused_until": until_iso,
        "duration": duration,
        "reason": (reason or "").strip() or "manual_pause",
        "created_at": utc_now(),
    }
    tmp = pause_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
    tmp.replace(pause_path)
    return get_pause_status(flag_path=flag_path, now_ts=now)


def set_muse_mode(action: str, *, reason: str = "", flag_path: Path | None = None) -> dict[str, Any]:
    resolved = _resolve_flag(flag_path)
    act = (action or "status").strip().lower()
    if act == "on":
        resolved.parent.mkdir(parents=True, exist_ok=True)
        payload = {"enabled": True, "updated_at": utc_now(), "reason": (reason or "").strip() or "manual"}
        tmp = resolved.with_suffix(".flag.tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
        tmp.replace(resolved)
        clear_muse_pause(flag_path=resolved)
    elif act == "off":
        resolved.unlink(missing_ok=True)
        clear_muse_pause(flag_path=resolved)
    elif act != "status":
        raise ValueError(f"Unsupported muse mode action: {action}")
    return get_muse_mode_status(flag_path=resolved)


def detect_caller(explicit: str = "") -> tuple[str, int]:
    clean = (explicit or "").strip()
    if clean:
        return clean, os.getppid()
    env_caller = (os.environ.get("MUSE_CALLER") or "").strip()
    if env_caller:
        return env_caller, os.getppid()
    ppid = os.getppid()
    try:
        proc = subprocess.run(["ps", "-o", "comm=", "-p", str(ppid)], check=False, capture_output=True, text=True, timeout=1.5)
        comm = Path((proc.stdout or "").strip()).name
        if comm:
            return f"cli:{comm}", ppid
    except (OSError, subprocess.SubprocessError):
        pass
    return "cli:unknown", ppid


def detect_tailscale_ip(timeout_s: float = 2.0) -> tuple[bool, str | None, str | None]:
    ts_bin = next((p for p in TAILSCALE_BINS if p.is_file()), None)
    if ts_bin is None:
        return False, None, "not_installed"
    try:
        proc = subprocess.run([str(ts_bin), "ip", "-4"], check=False, capture_output=True, text=True, timeout=timeout_s)
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                cand = line.strip()
                if re.match(r"^100\.\d+\.\d+\.\d+$", cand):
                    return True, cand, "connected"
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        return True, None, (err[0][:120] if err else "not_connected")
    except (OSError, subprocess.SubprocessError) as exc:
        return True, None, f"error:{exc}"


def is_ssh_port_open(host: str = "127.0.0.1", port: int = 22, timeout_s: float = 0.8) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def is_ssh_key_authorized(cfg: MuseConfig | None = None) -> bool:
    c = cfg or get_config()
    if not c.ssh_key_path.is_file() or not c.ssh_pub_path.is_file() or not c.auth_keys_path.is_file():
        return False
    try:
        pub = c.ssh_pub_path.read_text(encoding="utf-8").strip()
        auth = c.auth_keys_path.read_text(encoding="utf-8")
        return bool(pub) and (pub in auth)
    except OSError:
        return False


def _run_ui_sender_via_launchd(cmd: list[str], timeout_s: float = 45.0) -> tuple[int, str, str]:
    uid = os.getuid()
    token = secrets.token_hex(6)
    label = f"com.musemode.ui-oneshot-{token}"
    tmp_dir = Path(tempfile.gettempdir())
    plist_path = tmp_dir / f"{label}.plist"
    out_path = tmp_dir / f"{label}.out"
    err_path = tmp_dir / f"{label}.err"
    plist = {
        "Label": label,
        "ProgramArguments": cmd,
        "RunAtLoad": True,
        "StandardOutPath": str(out_path),
        "StandardErrorPath": str(err_path),
    }
    try:
        with plist_path.open("wb") as fh:
            plistlib.dump(plist, fh)
        boot = subprocess.run(
            ["/bin/launchctl", "bootstrap", f"gui/{uid}", str(plist_path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if boot.returncode != 0:
            return 74, "", (boot.stderr or boot.stdout or "launchd_bootstrap_failed").strip()

        deadline = time.time() + max(3.0, timeout_s)
        stdout_text = ""
        stderr_text = ""
        while time.time() < deadline:
            if out_path.is_file() and out_path.stat().st_size > 0:
                raw = out_path.read_text(encoding="utf-8", errors="replace").strip()
                if raw.endswith("}"):
                    stdout_text = raw
                    break
            time.sleep(0.15)
        if not stdout_text and out_path.is_file():
            stdout_text = out_path.read_text(encoding="utf-8", errors="replace").strip()
        if err_path.is_file():
            stderr_text = err_path.read_text(encoding="utf-8", errors="replace").strip()

        rc = 0
        if stdout_text:
            try:
                parsed = json.loads(stdout_text)
                err_code = str(parsed.get("error") or "")
                rc_map = {"screen_locked": 75, "accessibility_denied": 74, "muse_ui_busy": 76, "user_active": 77}
                if err_code in rc_map:
                    rc = rc_map[err_code]
                elif not parsed.get("ok"):
                    rc = 1
            except json.JSONDecodeError:
                rc = 1
        else:
            rc = 1
        return rc, stdout_text, stderr_text
    finally:
        subprocess.run(["/bin/launchctl", "bootout", f"gui/{uid}/{label}"], check=False, capture_output=True, timeout=5)
        for p in (plist_path, out_path, err_path):
            p.unlink(missing_ok=True)


def _run_ui_sender(cmd: list[str], timeout_s: float = 45.0, ui_sender: Path | None = None) -> tuple[int, str, str]:
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout_s)
    sender = ui_sender or get_config().ui_sender_bin
    if proc.returncode == 74 and cmd and Path(cmd[0]) == sender and sys.platform == "darwin":
        return _run_ui_sender_via_launchd(cmd, timeout_s=timeout_s)
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def check_ui_status(ui_sender: Path | None = None, cfg: MuseConfig | None = None) -> dict[str, Any]:
    c = cfg or get_config()
    sender = ui_sender or c.ui_sender_bin
    if not sender.is_file():
        return {"ok": False, "screen_locked": False, "accessibility": False, "muse_running": False, "error": "muse_ui_send_missing"}
    try:
        cmd = [str(sender), "--check", "--bundle-id", c.bundle_id, "--app-name", c.app_name, "--main-chat-title", c.main_chat_title]
        rc, raw, err_text = _run_ui_sender(cmd, timeout_s=8.0, ui_sender=sender)
        if raw:
            data = json.loads(raw)
            data["exit_code"] = rc
            return data
        return {"ok": False, "exit_code": rc, "error": err_text or "empty_check"}
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": f"check_failed:{exc}"}


def append_log(record: dict[str, Any], queue_root: Path | None = None) -> None:
    root = ensure_dirs(queue_root)
    with (root / "logs" / "dispatch.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def load_thread_state(queue_root: Path | None = None) -> dict[str, Any]:
    root = queue_root or get_config().queue_root
    path = root / "thread_state.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {
        "jobs_in_current_chat": 0,
        "last_workspace": None,
        "last_priority": None,
        "last_job_id": None,
        "total_rotations": 0,
        "rotation_reason": None,
        "updated_at": None,
    }


def save_thread_state(state: dict[str, Any], queue_root: Path | None = None) -> None:
    root = ensure_dirs(queue_root)
    path = root / "thread_state.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def should_rotate_chat(
    ui_status: dict[str, Any],
    workspace: str,
    priority: str,
    force_fresh: bool = False,
    queue_root: Path | None = None,
) -> tuple[bool, str]:
    cfg = get_config()
    if force_fresh:
        return True, "forced_fresh"
    if ui_status.get("in_main_chat") is True:
        return True, "leave_main_chat"
    state = load_thread_state(queue_root)
    if int(state.get("jobs_in_current_chat") or 0) >= cfg.max_jobs_per_chat:
        return True, "job_limit_reached"
    if state.get("last_workspace") and workspace and state.get("last_workspace") != workspace:
        return True, "workspace_changed"
    if state.get("last_priority") and priority and state.get("last_priority") != priority:
        return True, "priority_changed"
    if float(ui_status.get("chat_height_px") or 0) >= cfg.max_chat_height_px:
        return True, "dom_height_limit"
    return False, "reuse_side_chat"


def update_thread_state_after_submit(
    *,
    workspace: str,
    priority: str,
    job_id: str,
    rotated: bool,
    rotation_reason: str,
    queue_root: Path | None = None,
) -> dict[str, Any]:
    prev = load_thread_state(queue_root)
    updated = {
        "jobs_in_current_chat": 1 if rotated else (int(prev.get("jobs_in_current_chat") or 0) + 1),
        "last_workspace": workspace or prev.get("last_workspace"),
        "last_priority": priority or prev.get("last_priority"),
        "last_job_id": job_id or prev.get("last_job_id"),
        "total_rotations": (int(prev.get("total_rotations") or 0) + 1) if rotated else int(prev.get("total_rotations") or 0),
        "rotation_reason": rotation_reason,
        "updated_at": utc_now(),
    }
    save_thread_state(updated, queue_root)
    return updated


def expire_stale_in_progress(queue_root: Path | None = None, stale_seconds: float = IN_PROGRESS_STALE_SECONDS) -> list[str]:
    root = ensure_dirs(queue_root)
    now = time.time()
    expired: list[str] = []
    for p in sorted((root / "in_progress").glob("*.md")):
        try:
            age = now - p.stat().st_mtime
            if age > stale_seconds:
                p.replace(root / "done" / f"{p.stem}.stale.md")
                expired.append(p.stem)
                append_log({"event": "expired_stale_in_progress", "ts": utc_now(), "job_id": p.stem, "age_sec": round(age, 1)}, root)
        except OSError:
            continue
    return expired


def active_submitted_leases(queue_root: Path | None = None, ttl_seconds: float = SUBMIT_LEASE_SECONDS) -> list[str]:
    root = ensure_dirs(queue_root)
    now = time.time()
    active: list[str] = []
    for lf in sorted((root / "submitted_leases").glob("*.ts")):
        job_id = lf.stem
        if (root / "done" / f"{job_id}.done.json").is_file() or (root / "in_progress" / f"{job_id}.md").is_file():
            lf.unlink(missing_ok=True)
            continue
        try:
            ts = float(lf.read_text(encoding="utf-8").strip())
            if now - ts <= ttl_seconds:
                active.append(job_id)
            else:
                lf.unlink(missing_ok=True)
        except (OSError, ValueError):
            lf.unlink(missing_ok=True)
    return active


def write_submitted_lease(job_id: str, queue_root: Path | None = None) -> None:
    root = ensure_dirs(queue_root)
    (root / "submitted_leases" / f"{job_id}.ts").write_text(f"{time.time():.3f}\n", encoding="utf-8")


def clear_submitted_lease(job_id: str, queue_root: Path | None = None) -> None:
    root = queue_root or get_config().queue_root
    (root / "submitted_leases" / f"{job_id}.ts").unlink(missing_ok=True)


def has_higher_priority_work(priority: str, queue_root: Path | None = None) -> bool:
    root = ensure_dirs(queue_root)
    expire_stale_in_progress(root)
    idx = PRIORITY_ORDER.index(priority)
    for hp in PRIORITY_ORDER[:idx]:
        if any((root / "inbox" / PRIORITY_DIRS[hp]).glob("*.md")):
            return True
        if any((root / "in_progress").glob(f"{hp}_*.md")):
            return True
    return bool(priority != "p0" and any((root / "inbox").glob("*.md")))


def queue_counts(queue_root: Path | None = None) -> dict[str, int]:
    root = ensure_dirs(queue_root)
    counts: dict[str, int] = {prio: len(list((root / "inbox" / pdir).glob("*.md"))) for prio, pdir in PRIORITY_DIRS.items()}
    counts["legacy_inbox"] = len(list((root / "inbox").glob("*.md")))
    in_prog = list((root / "in_progress").glob("*.md"))
    counts["in_progress"] = len(in_prog)
    counts["active_leases"] = len(active_submitted_leases(root))
    counts["done"] = len(list((root / "done").glob("*.done.json")))
    counts["failed"] = len(list((root / "failed").glob("*.md")))
    return counts


def _extract_field(ticket_path: Path, field: str, default: str = "") -> str:
    try:
        head = ticket_path.read_text(encoding="utf-8", errors="ignore")[:1500]
    except OSError:
        return default
    m = re.search(rf"^\-\s+\*\*{re.escape(field)}:\*\*\s+`([^`]+)`", head, re.MULTILINE)
    return m.group(1).strip() if m else default


def _get_submit_attempts(job_id: str, queue_root: Path) -> int:
    p = queue_root / "attempts" / f"{job_id}.json"
    if not p.is_file():
        return 0
    try:
        return int((json.loads(p.read_text(encoding="utf-8"))).get("attempts") or 0)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return 0


def _record_submit_failure(job_id: str, error_msg: str, queue_root: Path) -> int:
    ensure_dirs(queue_root)
    count = _get_submit_attempts(job_id, queue_root) + 1
    p = queue_root / "attempts" / f"{job_id}.json"
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"job_id": job_id, "attempts": count, "last_error": error_msg, "updated_at": utc_now()}) + "\n", encoding="utf-8")
    tmp.replace(p)
    return count


def _clear_submit_attempts(job_id: str, queue_root: Path) -> None:
    (queue_root / "attempts" / f"{job_id}.json").unlink(missing_ok=True)


def build_ticket_markdown(
    *,
    job_id: str,
    priority: str,
    workspace: str,
    prompt_body: str,
    tailscale_ip: str | None,
    ssh_user: str,
    ssh_ready: bool,
    mode: str = "raw",
    caller: str = "",
    caller_pid: int | None = None,
    queue_root: Path | None = None,
) -> str:
    cfg = get_config()
    root = queue_root or cfg.queue_root
    pdir = PRIORITY_DIRS[priority]
    inbox_path = root / "inbox" / pdir / f"{job_id}.md"
    in_prog_path = root / "in_progress" / f"{job_id}.md"
    done_md_path = root / "done" / f"{job_id}.md"
    done_json_path = root / "done" / f"{job_id}.done.json"
    caller_line = f"- **Caller:** `{caller}` (pid={caller_pid or os.getppid()})\n" if caller else ""
    exec_block = (
        f"Run shell commands on your Mac over Tailscale SSH (`ssh {cfg.ssh_alias}` or "
        f"`ssh -i {cfg.ssh_key_path} {ssh_user}@{tailscale_ip}`), working in `{workspace}`."
        if (ssh_ready and tailscale_ip)
        else f"Target workspace: `{workspace}`."
    )
    contract = MODE_CONTRACTS.get(mode, "")
    mode_section = f"## Mode Contract ({mode})\n{contract}\n\n" if contract else ""
    return f"""# Muse Job: {job_id}

- **Priority:** `{priority}` ({pdir})
- **Mode:** `{mode}`
- **Workspace:** `{workspace}`
{caller_line}- **Ticket Path:** `{inbox_path}`
- **In-Progress Path:** `{in_prog_path}`
- **Done Ticket Path:** `{done_md_path}`
- **Completion Receipt JSON:** `{done_json_path}`

## Execution Environment
{exec_block}

{mode_section}## Task Instructions
{prompt_body.strip()}

## Required Completion Step
Move `{in_prog_path}` to `{done_md_path}` and write `{done_json_path}` (or run `muse-desktop finish {job_id} --status ok --summary "..."`).
"""


def build_trigger_line(
    *,
    job_id: str,
    ticket_path: Path,
    tailscale_ip: str | None,
    ssh_user: str,
    ssh_ready: bool,
    queue_root: Path | None = None,
) -> str:
    root = queue_root or get_config().queue_root
    done_json = root / "done" / f"{job_id}.done.json"
    if ssh_ready and tailscale_ip:
        return (
            f"Run queued job {job_id}: read {ticket_path}, execute on Mac "
            f"({ssh_user}@{tailscale_ip}) via Tailscale SSH, and write {done_json} when finished."
        )
    return f"Run queued job {job_id}: read {ticket_path}, complete deliverables, and write {done_json} when finished."


def get_system_status(queue_root: Path | None = None, ui_sender: Path | None = None) -> dict[str, Any]:
    cfg = get_config()
    root = ensure_dirs(queue_root)
    expire_stale_in_progress(root)
    ts_installed, ts_ip, ts_detail = detect_tailscale_ip()
    ssh_open = is_ssh_port_open()
    ssh_key_ok = is_ssh_key_authorized(cfg)
    ui = check_ui_status(ui_sender=ui_sender, cfg=cfg)
    return {
        "ts": utc_now(),
        "mode": "tailscale_ssh" if (ts_ip and ssh_open and ssh_key_ok) else "local_or_awaiting_ssh",
        "muse_mode": get_muse_mode_status(),
        "muse_pause": get_pause_status(),
        "tailscale_installed": ts_installed,
        "tailscale_ip": ts_ip,
        "tailscale_connected": bool(ts_ip),
        "tailscale_detail": ts_detail,
        "ssh_port_22_open": ssh_open,
        "ssh_key_authorized": ssh_key_ok,
        "ssh_user": getpass.getuser(),
        "ssh_ready": bool(ts_ip and ssh_open and ssh_key_ok),
        "ui": ui,
        "queue": queue_counts(root),
        "thread": load_thread_state(root),
    }


def submit_to_muse_ui(
    trigger_text: str,
    *,
    job_id: str = "",
    priority: str | None = None,
    workspace: str | None = None,
    require_idle: bool = False,
    require_ui_idle: bool | None = None,
    new_chat: bool = False,
    rotation_reason: str = "",
    wait_user_idle: float | None = None,
    max_idle_wait: float | None = None,
    require_user_idle: bool | None = None,
    dry_run: bool = False,
    queue_root: Path | None = None,
    ui_sender: Path | None = None,
) -> dict[str, Any]:
    cfg = get_config()
    if not dry_run and not get_muse_mode_status().get("enabled"):
        return {"ok": False, "disabled": True, "exit_code": 78, "error": "muse_mode_off", "fallback": "execute_locally"}
    if not dry_run and priority in ("p1", "p2"):
        pst = get_pause_status()
        if pst.get("paused"):
            return {
                "ok": False,
                "paused": True,
                "exit_code": 77,
                "error": "muse_paused",
                "remaining_sec": pst.get("remaining_sec", 0),
                "paused_until": pst.get("paused_until"),
            }
    root = ensure_dirs(queue_root)
    sender = ui_sender or cfg.ui_sender_bin
    lock_path = root / ".ui_submit.lock"
    last_ts_path = root / ".last_submit_ts"

    if wait_user_idle is None and priority in PRIORITY_DIRS:
        if priority == "p0":
            wait_user_idle = 1.5
            max_idle_wait = 4.0 if max_idle_wait is None else max_idle_wait
        else:
            wait_user_idle = cfg.bg_min_user_idle_seconds
            max_idle_wait = 5.0 if max_idle_wait is None else max_idle_wait

    effective_ui_idle = (not new_chat) if require_ui_idle is None else require_ui_idle
    effective_require_user_idle = (priority in ("p1", "p2")) if require_user_idle is None else require_user_idle

    with lock_path.open("w", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            expire_stale_in_progress(root)
            if require_idle:
                in_prog = list((root / "in_progress").glob("*.md"))
                leases = active_submitted_leases(root)
                if in_prog or leases:
                    return {"ok": False, "busy": True, "exit_code": 0, "in_progress": [p.stem for p in in_prog], "active_leases": leases, "error": "muse_busy_in_progress"}
            if priority and priority != "p0" and has_higher_priority_work(priority, root):
                return {"ok": False, "preempted": True, "exit_code": 0, "error": "higher_priority_work_active"}
            if not dry_run and last_ts_path.is_file():
                try:
                    last_ts = float(last_ts_path.read_text(encoding="utf-8").strip())
                    wait_s = MIN_SUBMIT_GAP_SECONDS - (time.time() - last_ts)
                    if wait_s > 0:
                        time.sleep(wait_s)
                except ValueError:
                    pass

            with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", encoding="utf-8", delete=False) as tf:
                tf.write(trigger_text)
                msg_path = Path(tf.name)
            try:
                cmd = [
                    str(sender),
                    "--send-file",
                    str(msg_path),
                    "--bundle-id",
                    cfg.bundle_id,
                    "--app-name",
                    cfg.app_name,
                    "--main-chat-title",
                    cfg.main_chat_title,
                ]
                if new_chat:
                    cmd.append("--new-chat")
                if effective_ui_idle:
                    cmd.append("--require-idle")
                if effective_require_user_idle:
                    cmd.append("--require-user-idle")
                if wait_user_idle and wait_user_idle > 0:
                    cmd.extend(["--wait-user-idle", str(wait_user_idle)])
                    if max_idle_wait is not None:
                        cmd.extend(["--max-idle-wait", str(max_idle_wait)])
                if dry_run:
                    cmd.append("--dry-run")
                rc, raw, err_text = _run_ui_sender(cmd, timeout_s=45.0, ui_sender=sender)
            finally:
                msg_path.unlink(missing_ok=True)

            try:
                res = json.loads(raw) if raw else {"ok": False, "error": err_text or "empty_output"}
            except json.JSONDecodeError:
                res = {"ok": False, "error": f"non_json:{raw[:200]}"}
            res["exit_code"] = rc
            if rc == 76 or res.get("error") == "muse_ui_busy":
                res["ok"] = False
                res["busy"] = True
                res["error"] = "muse_ui_busy"
            elif rc == 77 or res.get("error") == "user_active":
                res["ok"] = False
                res["user_active"] = True
                res["error"] = "user_active"
            if res.get("ok") and not dry_run:
                last_ts_path.write_text(f"{time.time():.3f}\n", encoding="utf-8")
                if job_id:
                    write_submitted_lease(job_id, root)
                if job_id or workspace:
                    update_thread_state_after_submit(
                        workspace=workspace or "",
                        priority=priority or "",
                        job_id=job_id,
                        rotated=bool(new_chat or res.get("created_new_chat")),
                        rotation_reason=rotation_reason or ("new_chat" if new_chat else "reuse_side_chat"),
                        queue_root=root,
                    )
            return res
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def read_completion_receipt(job_id: str, queue_root: Path | None = None) -> dict[str, Any] | None:
    root = queue_root or get_config().queue_root
    done_json = root / "done" / f"{job_id}.done.json"
    if done_json.is_file():
        try:
            data = json.loads(done_json.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            return None
    return None


def write_done_receipt(
    *,
    job_id: str,
    status: str = "ok",
    summary: str = "",
    files_changed: list[str] | None = None,
    commands_run: list[str] | None = None,
    tests_passed: bool | None = None,
    queue_root: Path | None = None,
) -> dict[str, Any]:
    root = ensure_dirs(queue_root)
    clean_status = "ok" if (status or "").strip().lower() == "ok" else "error"
    done_md = root / "done" / f"{job_id}.md"
    for cand in (
        root / "in_progress" / f"{job_id}.md",
        root / "inbox" / f"{job_id}.md",
        *(root / "inbox" / pd / f"{job_id}.md" for pd in PRIORITY_DIRS.values()),
    ):
        if cand.is_file():
            cand.replace(done_md)
            break
    clear_submitted_lease(job_id, root)
    _clear_submit_attempts(job_id, root)
    payload = {
        "job_id": job_id,
        "status": clean_status,
        "summary": (summary or ("Completed cleanly." if clean_status == "ok" else "Failed.")).strip(),
        "files_changed": list(files_changed or []),
        "commands_run": list(commands_run or []),
        "tests_passed": (clean_status == "ok") if tests_passed is None else bool(tests_passed),
        "finished_at": utc_now(),
    }
    done_json = root / "done" / f"{job_id}.done.json"
    tmp = done_json.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(done_json)
    return payload


def _dead_letter_ticket(ticket: Path, job_id: str, priority: str, attempts: int, error_msg: str, queue_root: Path) -> dict[str, Any]:
    ensure_dirs(queue_root)
    failed_md = queue_root / "failed" / f"{job_id}.md"
    if ticket.is_file():
        ticket.replace(failed_md)
    clear_submitted_lease(job_id, queue_root)
    _clear_submit_attempts(job_id, queue_root)
    fail_json = queue_root / "failed" / f"{job_id}.failed.json"
    tmp_f = fail_json.with_suffix(".json.tmp")
    tmp_f.write_text(
        json.dumps({"job_id": job_id, "priority": priority, "status": "error", "attempts": attempts, "error": error_msg, "failed_at": utc_now()}, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_f.replace(fail_json)
    done_json = queue_root / "done" / f"{job_id}.done.json"
    if not done_json.exists():
        write_done_receipt(
            job_id=job_id,
            status="error",
            summary=f"Dead-lettered after {attempts} failed submit attempts ({error_msg}).",
            tests_passed=False,
            queue_root=queue_root,
        )
    append_log({"event": "dead_lettered", "ts": utc_now(), "job_id": job_id, "priority": priority, "attempts": attempts, "error": error_msg}, queue_root)
    return {"ok": False, "state": "dead_lettered", "job_id": job_id, "priority": priority, "attempts": attempts, "error": error_msg, "failed_path": str(failed_md)}


def drain_next_ticket(
    *,
    dry_run: bool = False,
    queue_root: Path | None = None,
    ui_sender: Path | None = None,
    max_attempts: int | None = None,
) -> tuple[int, dict[str, Any]]:
    cfg = get_config()
    if not dry_run and not get_muse_mode_status().get("enabled"):
        return 0, {"ok": False, "state": "muse_mode_off", "disabled": True, "fallback": "execute_locally"}
    root = ensure_dirs(queue_root)
    attempts_cap = cfg.max_submit_attempts if max_attempts is None else int(max_attempts)

    candidates: list[tuple[str, Path]] = []
    for prio in PRIORITY_ORDER:
        for ticket in sorted((root / "inbox" / PRIORITY_DIRS[prio]).glob("*.md")):
            candidates.append((prio, ticket))
        if prio == "p0":
            for legacy in sorted((root / "inbox").glob("*.md")):
                candidates.append(("p0", legacy))
    if not candidates:
        return 0, {"ok": True, "state": "queue_empty"}

    prio, ticket = candidates[0]
    job_id = ticket.stem
    if not dry_run and prio in ("p1", "p2"):
        pst = get_pause_status()
        if pst.get("paused"):
            return 0, {"ok": True, "state": "muse_paused", "job_id": job_id, "remaining_sec": pst.get("remaining_sec", 0)}

    st = get_system_status(queue_root=root, ui_sender=ui_sender)
    if st["ui"].get("screen_locked"):
        return 75, {"ok": False, "state": "paused_screen_locked"}

    ws = _extract_field(ticket, "Workspace")
    rotate, rotate_reason = should_rotate_chat(st["ui"], ws, prio, queue_root=root)
    trigger = build_trigger_line(
        job_id=job_id,
        ticket_path=ticket,
        tailscale_ip=st.get("tailscale_ip"),
        ssh_user=st.get("ssh_user") or getpass.getuser(),
        ssh_ready=bool(st.get("ssh_ready")),
        queue_root=root,
    )
    ui_res = submit_to_muse_ui(
        trigger,
        job_id=job_id,
        priority=prio,
        workspace=ws,
        require_idle=True,
        require_ui_idle=(not rotate),
        new_chat=rotate,
        rotation_reason=rotate_reason,
        dry_run=dry_run,
        queue_root=root,
        ui_sender=ui_sender,
    )
    if ui_res.get("busy"):
        return 0, {"ok": True, "state": "busy_in_progress", "in_progress": ui_res.get("in_progress"), "active_leases": ui_res.get("active_leases")}
    if ui_res.get("paused"):
        return 0, {"ok": True, "state": "muse_paused", "job_id": job_id, "remaining_sec": ui_res.get("remaining_sec", 0)}
    if ui_res.get("user_active") or ui_res.get("exit_code") == 77:
        return 0, {"ok": True, "state": "paused_user_active", "job_id": job_id}
    if ui_res.get("screen_locked") or ui_res.get("exit_code") == 75:
        return 75, {"ok": False, "state": "paused_screen_locked", "job_id": job_id}

    if ui_res.get("ok"):
        _clear_submit_attempts(job_id, root)
        append_log({"event": "drain_submit", "ts": utc_now(), "job_id": job_id, "priority": prio, "ui": ui_res}, root)
        return 0, {"ok": True, "job_id": job_id, "priority": prio, "ui": ui_res}

    err_msg = str(ui_res.get("error") or "submit_failed")
    attempts = _record_submit_failure(job_id, err_msg, root) if not dry_run else 0
    if not dry_run and attempts >= attempts_cap:
        return 1, _dead_letter_ticket(ticket, job_id, prio, attempts, err_msg, root)
    append_log({"event": "drain_submit", "ts": utc_now(), "job_id": job_id, "priority": prio, "attempts": attempts, "ui": ui_res}, root)
    return 1, {"ok": False, "job_id": job_id, "priority": prio, "attempts": attempts, "ui": ui_res}


def cancel_jobs(target: str, queue_root: Path | None = None) -> dict[str, Any]:
    root = ensure_dirs(queue_root)
    want_all = (target or "").strip().lower() == "all"
    cancelled: list[dict[str, str]] = []
    search_dirs: list[tuple[str, Path]] = [
        ("in_progress", root / "in_progress"),
        ("inbox_p0", root / "inbox" / PRIORITY_DIRS["p0"]),
        ("inbox_p1", root / "inbox" / PRIORITY_DIRS["p1"]),
        ("inbox_p2", root / "inbox" / PRIORITY_DIRS["p2"]),
        ("inbox_legacy", root / "inbox"),
    ]
    for loc, folder in search_dirs:
        if not folder.is_dir():
            continue
        for ticket in sorted(folder.glob("*.md")):
            jid = ticket.stem
            if not want_all and jid != target:
                continue
            dest = root / "cancelled" / f"{jid}.md"
            ticket.replace(dest)
            clear_submitted_lease(jid, root)
            _clear_submit_attempts(jid, root)
            cancelled.append({"job_id": jid, "from": loc, "cancelled_path": str(dest)})
            append_log({"event": "cancelled", "ts": utc_now(), "job_id": jid, "from": loc}, root)
    if want_all:
        for lf in sorted((root / "submitted_leases").glob("*.ts")):
            lf.unlink(missing_ok=True)
    else:
        clear_submitted_lease(target, root)
    return {"ok": True, "target": target, "cancelled_count": len(cancelled), "cancelled": cancelled}


def inspect_queue_items(queue_root: Path | None = None) -> list[dict[str, Any]]:
    root = ensure_dirs(queue_root)
    now = time.time()
    leases = set(active_submitted_leases(root))
    items: list[dict[str, Any]] = []
    sources: list[tuple[str, str, Path]] = [
        ("in_progress", "active", root / "in_progress"),
        ("inbox", "p0", root / "inbox" / PRIORITY_DIRS["p0"]),
        ("inbox", "p1", root / "inbox" / PRIORITY_DIRS["p1"]),
        ("inbox", "p2", root / "inbox" / PRIORITY_DIRS["p2"]),
        ("inbox", "p0", root / "inbox"),
    ]
    for state, default_prio, folder in sources:
        if not folder.is_dir():
            continue
        for ticket in sorted(folder.glob("*.md")):
            jid = ticket.stem
            prio = default_prio
            if state == "in_progress":
                for p in PRIORITY_ORDER:
                    if jid.startswith(f"{p}_"):
                        prio = p
                        break
            try:
                age_sec = round(max(0.0, now - ticket.stat().st_mtime))
            except OSError:
                age_sec = 0
            items.append(
                {
                    "job_id": jid,
                    "state": "submitted_lease" if (state == "inbox" and jid in leases) else state,
                    "priority": prio,
                    "workspace": _extract_field(ticket, "Workspace", "unknown"),
                    "caller": _extract_field(ticket, "Caller", "unknown"),
                    "age_sec": age_sec,
                    "attempts": _get_submit_attempts(jid, root),
                }
            )
    return items


def teardown_muse_runtime(
    *,
    queue_root: Path | None = None,
    flag_path: Path | None = None,
    stop_app: bool = True,
    clear_queue: bool = True,
    unload_drainer: bool = True,
) -> dict[str, Any]:
    cfg = get_config()
    resolved_flag = _resolve_flag(flag_path, cfg)
    resolved_flag.unlink(missing_ok=True)
    clear_muse_pause(flag_path=resolved_flag)
    cancelled_count = int(cancel_jobs("all", queue_root=queue_root).get("cancelled_count") or 0) if clear_queue else 0

    drainer_unloaded = False
    if unload_drainer and sys.platform == "darwin" and cfg.drainer_plist.is_file():
        proc = subprocess.run(
            ["/bin/launchctl", "bootout", f"gui/{os.getuid()}", str(cfg.drainer_plist)],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        drainer_unloaded = proc.returncode == 0

    killed_pids: list[int] = []
    app_stopped = False
    if stop_app:
        my_pid = os.getpid()
        for pat in ("muse-desktop exec", "muse-mode exec", "muse-ui-send", "muse_mode.drainer"):
            try:
                pg = subprocess.run(["pgrep", "-f", pat], check=False, capture_output=True, text=True, timeout=2)
                for line in (pg.stdout or "").splitlines():
                    try:
                        pid = int(line.strip())
                    except ValueError:
                        continue
                    if pid > 1 and pid != my_pid:
                        try:
                            os.kill(pid, 15)
                            killed_pids.append(pid)
                        except OSError:
                            pass
            except (OSError, subprocess.SubprocessError):
                pass
        if sys.platform == "darwin":
            subprocess.run(["osascript", "-e", f'tell application "{cfg.app_name}" to quit'], check=False, capture_output=True, timeout=3)
            subprocess.run(["pkill", "-x", cfg.app_name], check=False, capture_output=True, timeout=2)
            app_stopped = True

    return {
        "enabled": False,
        "flag_path": str(resolved_flag),
        "cancelled_count": cancelled_count,
        "drainer_unloaded": drainer_unloaded,
        "killed_pids": sorted(set(killed_pids)),
        "app_stopped": app_stopped,
    }


def arm_muse_runtime() -> dict[str, Any]:
    cfg = get_config()
    if sys.platform == "darwin" and cfg.drainer_plist.is_file():
        proc = subprocess.run(
            ["/bin/launchctl", "bootstrap", f"gui/{os.getuid()}", str(cfg.drainer_plist)],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return {"drainer_loaded": proc.returncode == 0}
    return {"drainer_loaded": False}


def _is_drainer_loaded(cfg: MuseConfig) -> bool:
    if sys.platform != "darwin":
        return False
    try:
        proc = subprocess.run(["/bin/launchctl", "list"], check=False, capture_output=True, text=True, timeout=3)
        return cfg.drainer_label in (proc.stdout or "")
    except (OSError, subprocess.SubprocessError):
        return False


def run_doctor(
    *,
    queue_root: Path | None = None,
    ui_sender: Path | None = None,
    open_settings: bool = False,
) -> dict[str, Any]:
    cfg = get_config()
    st = get_system_status(queue_root=queue_root, ui_sender=ui_sender)
    ui = st["ui"]
    sender = ui_sender or cfg.ui_sender_bin
    drainer_loaded = _is_drainer_loaded(cfg)
    checks = [
        {"name": "muse_ui_send_binary", "ok": sender.is_file(), "detail": str(sender) if sender.is_file() else f"missing:{sender}", "fix": "Run ./scripts/install.sh to compile swift/muse_ui_send.swift."},
        {"name": "macos_accessibility", "ok": bool(ui.get("accessibility")), "detail": "granted" if ui.get("accessibility") else str(ui.get("error") or "denied"), "fix": "System Settings -> Privacy & Security -> Accessibility -> allow Terminal / launchd."},
        {"name": "screen_unlocked", "ok": not bool(ui.get("screen_locked")), "detail": "locked" if ui.get("screen_locked") else "unlocked", "fix": "Unlock the Mac screen."},
        {"name": "tailscale_connected", "ok": bool(st.get("tailscale_connected")), "detail": str(st.get("tailscale_ip") or st.get("tailscale_detail") or "not_connected"), "fix": "Open Tailscale and sign in if remote SSH execution is needed."},
        {"name": "ssh_port_22", "ok": bool(st.get("ssh_port_22_open")), "detail": "open" if st.get("ssh_port_22_open") else "closed", "fix": "System Settings -> General -> Sharing -> enable Remote Login."},
        {"name": "ssh_key_authorized", "ok": bool(st.get("ssh_key_authorized")), "detail": "ready" if st.get("ssh_key_authorized") else "missing", "fix": f"Add {cfg.ssh_pub_path} to ~/.ssh/authorized_keys."},
        {"name": "drainer_launchagent", "ok": (drainer_loaded if st["muse_mode"].get("enabled") else not drainer_loaded), "detail": "loaded" if drainer_loaded else "unloaded", "fix": "Run `muse-mode on` to load or `muse-mode off` to unload."},
    ]
    if open_settings and sys.platform == "darwin" and not ui.get("accessibility"):
        subprocess.run(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"], check=False, capture_output=True, timeout=3)
    failed = [c for c in checks if not c["ok"]]
    return {"ok": len(failed) == 0, "muse_mode": st["muse_mode"], "muse_pause": st["muse_pause"], "queue": st["queue"], "checks": checks, "fixes": [c["fix"] for c in failed]}


def wait_for_completion_receipt(job_id: str, timeout_s: float = 900.0, queue_root: Path | None = None, poll_interval_s: float = 2.0) -> dict[str, Any] | None:
    deadline = time.time() + float(timeout_s)
    while time.time() < deadline:
        rec = read_completion_receipt(job_id, queue_root=queue_root)
        if rec is not None:
            return rec
        time.sleep(poll_interval_s)
    return None


def cmd_mode(args: argparse.Namespace) -> int:
    action = (args.action or "status").strip().lower()
    skip_runtime = bool(getattr(args, "no_runtime", False) or os.environ.get("MUSE_SKIP_RUNTIME_CONTROL"))
    if action == "pause":
        st_mode = get_muse_mode_status()
        if not st_mode.get("enabled"):
            out = {"ok": False, "error": "muse_mode_off", "muse_mode": st_mode}
            print(json.dumps(out, indent=2, sort_keys=True) if args.json else "Muse Mode is OFF (nothing to pause).")
            return 0
        pst = set_muse_pause(getattr(args, "duration", "30m") or "30m", reason=getattr(args, "reason", "") or "")
        out = {"ok": True, "muse_mode": st_mode, "muse_pause": pst}
        print(json.dumps(out, indent=2, sort_keys=True) if args.json else f"Muse Mode: PAUSED ({pst['remaining_sec']}s remaining)")
        return 0
    if action == "resume":
        pst = clear_muse_pause()
        st_mode = get_muse_mode_status()
        out = {"ok": True, "muse_mode": st_mode, "muse_pause": pst}
        print(json.dumps(out, indent=2, sort_keys=True) if args.json else f"Muse Mode: {'ON' if st_mode['enabled'] else 'OFF'} (pause cleared)")
        return 0
    if action == "off":
        if skip_runtime:
            out = set_muse_mode("off")
        else:
            extra = teardown_muse_runtime(stop_app=not getattr(args, "keep_app", False), clear_queue=not getattr(args, "keep_queue", False), unload_drainer=True)
            out = {**get_muse_mode_status(), **extra}
        print(json.dumps(out, indent=2, sort_keys=True) if args.json else f"Muse Mode: OFF (cancelled={out.get('cancelled_count', 0)})")
        return 0
    if action == "on":
        st = set_muse_mode("on", reason=getattr(args, "reason", "") or "")
        extra = {} if skip_runtime else arm_muse_runtime()
        out = {**st, **extra}
        print(json.dumps(out, indent=2, sort_keys=True) if args.json else f"Muse Mode: ON (reason={st.get('reason')})")
        return 0
    st = get_muse_mode_status()
    pst = get_pause_status()
    out = {**st, "muse_pause": pst}
    if args.json:
        print(json.dumps(out, indent=2, sort_keys=True))
    else:
        lbl = "ON" if st["enabled"] else "OFF"
        print(f"Muse Mode: {lbl}" + (f" (PAUSED {pst['remaining_sec']}s)" if pst.get("paused") else ""))
    return 0


def cmd_exec(args: argparse.Namespace) -> int:
    if not args.dry_run and not get_muse_mode_status().get("enabled"):
        print(json.dumps({"ok": False, "disabled": True, "error": "muse_mode_off", "fallback": "execute_locally"}))
        return 78
    root = ensure_dirs()
    if args.prompt_file:
        prompt_body = Path(args.prompt_file).expanduser().read_text(encoding="utf-8")
    elif args.prompt:
        prompt_body = args.prompt
    elif not sys.stdin.isatty():
        prompt_body = sys.stdin.read()
    else:
        print("Error: provide --prompt, --prompt-file, or stdin.", file=sys.stderr)
        return 2
    prompt_body = prompt_body.strip()
    if not prompt_body:
        print("Error: empty prompt.", file=sys.stderr)
        return 2

    priority = args.priority
    mode = args.mode
    workspace = str(Path(args.workspace).expanduser().resolve())
    caller, caller_pid = detect_caller(getattr(args, "caller", "") or "")
    label = slugify(args.label or Path(workspace).name)
    job_id = f"{priority}_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}_{label}_{secrets.token_hex(2)}"
    st = get_system_status(queue_root=root)
    ticket_path = root / "inbox" / PRIORITY_DIRS[priority] / f"{job_id}.md"
    ticket_path.write_text(
        build_ticket_markdown(
            job_id=job_id,
            priority=priority,
            workspace=workspace,
            prompt_body=prompt_body,
            tailscale_ip=st.get("tailscale_ip"),
            ssh_user=st.get("ssh_user") or getpass.getuser(),
            ssh_ready=bool(st.get("ssh_ready")),
            mode=mode,
            caller=caller,
            caller_pid=caller_pid,
            queue_root=root,
        ),
        encoding="utf-8",
    )
    append_log({"event": "queued", "ts": utc_now(), "job_id": job_id, "priority": priority, "mode": mode, "caller": caller, "caller_pid": caller_pid, "workspace": workspace}, root)
    if args.queue_only:
        print(json.dumps({"ok": True, "queued_only": True, "job_id": job_id, "ticket_path": str(ticket_path)}))
        return 0
    trigger = build_trigger_line(job_id=job_id, ticket_path=ticket_path, tailscale_ip=st.get("tailscale_ip"), ssh_user=st.get("ssh_user") or getpass.getuser(), ssh_ready=bool(st.get("ssh_ready")), queue_root=root)
    rotate, rotate_reason = should_rotate_chat(st["ui"], workspace, priority, force_fresh=bool(args.fresh_chat), queue_root=root)
    ui_res = submit_to_muse_ui(trigger, job_id=job_id, priority=priority, workspace=workspace, require_idle=(not args.dry_run), require_ui_idle=(not rotate), new_chat=rotate, rotation_reason=rotate_reason, dry_run=args.dry_run, queue_root=root)
    if not ui_res.get("ok"):
        print(json.dumps({"ok": False, "job_id": job_id, "ui": ui_res}))
        return int(ui_res.get("exit_code") or 1)
    if args.dry_run or args.no_wait:
        print(json.dumps({"ok": True, "job_id": job_id, "submitted": True, "dry_run": bool(args.dry_run)}))
        return 0
    rec = wait_for_completion_receipt(job_id, timeout_s=float(args.timeout), queue_root=root)
    if rec is None:
        print(json.dumps({"ok": False, "job_id": job_id, "error": "timeout_waiting_for_receipt"}))
        return 124
    print(json.dumps(rec, indent=2))
    return 0 if str(rec.get("status")).lower() == "ok" else 1


def cmd_status(args: argparse.Namespace) -> int:
    print(json.dumps(get_system_status(), indent=2, sort_keys=True))
    return 0


def cmd_who(args: argparse.Namespace) -> int:
    print(
        json.dumps(
            {
                "muse_mode": get_muse_mode_status(),
                "muse_pause": get_pause_status(),
                "jobs": inspect_queue_items(),
            },
            indent=2,
        )
    )
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    print(json.dumps(cancel_jobs(args.target), indent=2))
    return 0


def cmd_finish(args: argparse.Namespace) -> int:
    rec = write_done_receipt(
        job_id=args.job_id,
        status=args.status,
        summary=args.summary,
        files_changed=args.files,
        commands_run=args.commands,
    )
    print(json.dumps(rec, indent=2))
    return 0 if rec["status"] == "ok" else 1


def cmd_doctor(args: argparse.Namespace) -> int:
    res = run_doctor(open_settings=bool(args.open_settings))
    print(json.dumps(res, indent=2))
    return 0 if res["ok"] else 1


def cmd_drain(args: argparse.Namespace) -> int:
    rc, payload = drain_next_ticket(dry_run=bool(args.dry_run))
    print(json.dumps(payload))
    return rc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="muse-desktop", description="Priority-queued macOS desktop AI bridge.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show system, UI, and queue status")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=cmd_status)

    p_mode = sub.add_parser("mode", help="Toggle or pause Muse Mode")
    p_mode.add_argument("action", choices=("on", "off", "status", "pause", "resume"), nargs="?", default="status")
    p_mode.add_argument("--duration", default="30m")
    p_mode.add_argument("--reason", default="")
    p_mode.add_argument("--keep-app", action="store_true")
    p_mode.add_argument("--keep-queue", action="store_true")
    p_mode.add_argument("--no-runtime", action="store_true")
    p_mode.add_argument("--json", action="store_true")
    p_mode.set_defaults(func=cmd_mode)

    p_who = sub.add_parser("who", help="Show active/queued jobs and caller attribution")
    p_who.add_argument("--json", action="store_true")
    p_who.set_defaults(func=cmd_who)

    p_cancel = sub.add_parser("cancel", help="Cancel a job_id or all jobs")
    p_cancel.add_argument("target")
    p_cancel.add_argument("--json", action="store_true")
    p_cancel.set_defaults(func=cmd_cancel)

    p_finish = sub.add_parser("finish", help="Write atomic completion receipt")
    p_finish.add_argument("job_id")
    p_finish.add_argument("--status", choices=("ok", "error"), default="ok")
    p_finish.add_argument("--summary", default="")
    p_finish.add_argument("--files", nargs="*", default=[])
    p_finish.add_argument("--commands", nargs="*", default=[])
    p_finish.set_defaults(func=cmd_finish)

    p_doc = sub.add_parser("doctor", help="Verify macOS Accessibility, SSH, Tailscale, and drainer")
    p_doc.add_argument("--open-settings", action="store_true")
    p_doc.add_argument("--json", action="store_true")
    p_doc.set_defaults(func=cmd_doctor)

    p_drain = sub.add_parser("drain", help="Submit next highest-priority pending ticket")
    p_drain.add_argument("--dry-run", action="store_true")
    p_drain.set_defaults(func=cmd_drain)

    p_exec = sub.add_parser("exec", help="Queue and dispatch a job")
    p_exec.add_argument("--workspace", default=os.getcwd())
    p_exec.add_argument("--priority", choices=("p0", "p1", "p2"), default="p0")
    p_exec.add_argument("--mode", choices=DISPATCH_MODES, default="raw")
    p_exec.add_argument("--fresh-chat", action="store_true")
    p_exec.add_argument("--prompt", default="")
    p_exec.add_argument("--prompt-file", default="")
    p_exec.add_argument("--label", default="")
    p_exec.add_argument("--caller", default="")
    p_exec.add_argument("--timeout", type=int, default=900)
    p_exec.add_argument("--no-wait", action="store_true")
    p_exec.add_argument("--queue-only", action="store_true")
    p_exec.add_argument("--dry-run", action="store_true")
    p_exec.set_defaults(func=cmd_exec)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
