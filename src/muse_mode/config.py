"""Configuration loader for muse-mode (~/.config/muse-mode/config.json + env overrides)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_CONFIG: dict[str, Any] = {
    "app_name": "Muse",
    "bundle_id": "com.meta.endo",
    "main_chat_title": "Main chat",
    "ssh_alias": "workstation-mac",
    "bg_min_user_idle_seconds": 60.0,
    "max_submit_attempts": 3,
    "max_jobs_per_chat": 3,
    "max_chat_height_px": 8000.0,
}


@dataclass(frozen=True)
class MuseConfig:
    queue_root: Path
    state_dir: Path
    flag_path: Path
    pause_path: Path
    ui_sender_bin: Path
    drainer_plist: Path
    drainer_label: str
    ssh_key_path: Path
    ssh_pub_path: Path
    auth_keys_path: Path
    app_name: str
    bundle_id: str
    main_chat_title: str
    ssh_alias: str
    bg_min_user_idle_seconds: float
    max_submit_attempts: int
    max_jobs_per_chat: int
    max_chat_height_px: float


def load_user_config(config_path: Path | None = None) -> dict[str, Any]:
    home = Path.home()
    path = config_path or Path(
        os.environ.get("MUSE_MODE_CONFIG", str(home / ".config" / "muse-mode" / "config.json"))
    )
    merged = dict(DEFAULT_CONFIG)
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged.update(raw)
        except (OSError, json.JSONDecodeError):
            pass
    return merged


def get_config() -> MuseConfig:
    home = Path.home()
    raw = load_user_config()
    state_dir = Path(os.environ.get("MUSE_MODE_STATE_DIR", str(home / ".local" / "state" / "muse-mode")))
    flag_path = Path(os.environ.get("MUSE_MODE_FLAG", str(state_dir / "muse_mode.flag")))
    queue_root = Path(os.environ.get("MUSE_QUEUE_ROOT", str(home / ".local" / "share" / "muse-mode-queue")))
    ui_sender_bin = Path(os.environ.get("MUSE_UI_SENDER_BIN", str(home / ".local" / "bin" / "muse-ui-send")))
    drainer_plist = Path(
        os.environ.get(
            "MUSE_DRAINER_PLIST",
            str(home / "Library" / "LaunchAgents" / "com.musemode.drainer.plist"),
        )
    )
    ssh_key_path = Path(os.environ.get("MUSE_SSH_KEY", str(home / ".ssh" / "muse_mode_ed25519")))
    return MuseConfig(
        queue_root=queue_root,
        state_dir=state_dir,
        flag_path=flag_path,
        pause_path=flag_path.parent / "muse_pause.json",
        ui_sender_bin=ui_sender_bin,
        drainer_plist=drainer_plist,
        drainer_label=os.environ.get("MUSE_DRAINER_LABEL", "com.musemode.drainer"),
        ssh_key_path=ssh_key_path,
        ssh_pub_path=Path(f"{ssh_key_path}.pub"),
        auth_keys_path=home / ".ssh" / "authorized_keys",
        app_name=str(os.environ.get("MUSE_APP_NAME", raw["app_name"])),
        bundle_id=str(os.environ.get("MUSE_BUNDLE_ID", raw["bundle_id"])),
        main_chat_title=str(os.environ.get("MUSE_MAIN_CHAT_TITLE", raw["main_chat_title"])),
        ssh_alias=str(os.environ.get("MUSE_SSH_ALIAS", raw["ssh_alias"])),
        bg_min_user_idle_seconds=float(
            os.environ.get("MUSE_BG_MIN_USER_IDLE_SECONDS", raw["bg_min_user_idle_seconds"])
        ),
        max_submit_attempts=int(os.environ.get("MUSE_MAX_SUBMIT_ATTEMPTS", raw["max_submit_attempts"])),
        max_jobs_per_chat=int(os.environ.get("MUSE_MAX_JOBS_PER_CHAT", raw["max_jobs_per_chat"])),
        max_chat_height_px=float(os.environ.get("MUSE_MAX_CHAT_HEIGHT_PX", raw["max_chat_height_px"])),
    )
