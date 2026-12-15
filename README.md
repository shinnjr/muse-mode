# muse-mode

A priority-queued macOS desktop AI bridge built to offload heavy coding and auto-repair work from IDE chat sessions to a desktop AI app without stealing window focus, dropping completion receipts, or ignoring its off switch.

Built after running 801 real queued jobs in production (`705` completed), then hardened around the exact failure modes that showed up in the logs.

More writeup and context: [jamesshinn.com/muse-mode](https://jamesshinn.com/muse-mode)

## Architecture

```mermaid
flowchart LR
  Caller["IDE Chat or Cron Daemon"] -->|"muse-mode exec (p0/p1/p2)"| Switch{"Kill Switch & Pause Check"}
  Switch -->|"OFF"| Fallback["Return fallback: execute_locally"]
  Switch -->|"PAUSED (p1/p2)"| Queue["Hold in Priority Inbox"]
  Switch -->|"ON"| Queue
  Queue -->|"30s Drainer"| Idle{"User Idle >= 60s? (p1/p2)"}
  Idle -->|"User Typing"| Queue
  Idle -->|"Idle or p0"| Swift["muse-ui-send (macOS AX + CGEvent)"]
  Swift -->|"<= 3 retries"| App["Desktop AI App + Tailscale SSH"]
  Swift -->|"> 3 submit failures"| Failed["Dead-Letter failed/ + error receipt"]
  App -->|"muse-run-ticket / finish"| Receipt["Atomic .done.json Receipt"]
```

## Lessons Learned From 800+ Jobs

Running an automated UI bridge across hundreds of jobs exposes problems that toy wrappers miss:

1. **Off must mean off.** A polite flag that only mutes hook warnings leaves background daemons and other chats launching the app anyway. `muse-mode off` removes the state flag, parks pending tickets in `cancelled/`, clears leases, unloads the `launchd` drainer, stops active workers, quits the desktop app, and returns `{"fallback": "execute_locally"}` to any caller.
2. **Background jobs must yield while you are typing.** Waiting 2 seconds and clicking anyway still steals window focus mid-sentence. `p1` and `p2` jobs pass `--require-user-idle` to the Swift bridge and refuse with `user_active` before touching the window if you touched the keyboard or mouse inside the idle window (60 seconds by default). Use `muse-mode pause 30m` when you want background jobs completely quiet for a stretch.
3. **Tag every ticket with its caller.** When three agents or cron scripts share one queue, you need `muse-mode who` to see whether a job came from an interactive chat, a repair daemon, or the CLI, plus `muse-mode cancel <job_id|all>` to stop it cleanly.
4. **Never trust an LLM to write its own completion file.** Across 801 queued jobs, we saw 265 stall nudges and 38 timeouts because the worker model forgot to write `.done.json` at the end. Wrapping command execution with `muse-run-ticket` (or calling `muse-desktop finish <job_id>`) writes the receipt atomically in Python.
5. **Cap retries with a dead-letter folder.** Five `empty_output` UI errors caused the drainer to re-submit the same ticket repeatedly. After 3 failed submits, the ticket moves to `failed/` with an error `.done.json` so blocked callers fail fast instead of looping.
6. **Ship a 2-second permission doctor.** Ninety-eight early failures came from macOS Accessibility grants (`accessibility_denied`). `muse-mode doctor` checks Accessibility, screen lock, Tailscale, SSH, and `launchd` status in one pass and opens the exact System Settings pane when `--open-settings` is passed.

## Quickstart (macOS)

Requirements: macOS with Xcode Command Line Tools (`swiftc`) and Python 3.11+.

```bash
git clone https://github.com/shinnjr/muse-mode.git
cd muse-mode
./scripts/install.sh --with-launchd
muse-mode doctor --open-settings
```

By default, Muse Mode starts **OFF**. Nothing runs in the background until you turn it on:

```bash
muse-mode on
muse-mode exec --priority p0 --mode build --workspace ~/dev/my-repo --prompt "Fix failing unit tests"
```

## Daily Commands

| Command | What it does |
| :--- | :--- |
| `muse-mode on` | Enable dispatch, clear any pause, and load the 30-second background drainer. |
| `muse-mode off` | Hard kill switch: disable dispatch, park queued jobs, unload drainer, stop workers, quit app. |
| `muse-mode pause 30m` | Pause background (`p1`/`p2`) UI automation for 30 minutes without wiping the queue. |
| `muse-mode resume` | Clear an active pause immediately. |
| `muse-mode who` | Show active and queued jobs with priority, caller, workspace, age, and retry count. |
| `muse-mode cancel <job_id\|all>` | Move one job or the entire queue to `cancelled/` and clear its lease. |
| `muse-mode doctor` | Verify Accessibility permissions, screen lock, Tailscale, SSH, and `launchd` state. |
| `muse-run-ticket <job_id> -- <cmd>` | Run a command and write an atomic `.done.json` receipt automatically on exit. |

## Configuration

`muse-mode` reads optional overrides from `~/.config/muse-mode/config.json` (plus environment variables):

```json
{
  "app_name": "Muse",
  "bundle_id": "com.meta.endo",
  "main_chat_title": "Main chat",
  "ssh_alias": "workstation-mac",
  "bg_min_user_idle_seconds": 60,
  "max_submit_attempts": 3
}
```

## License

All Rights Reserved (Source-Available, View-Only). Copyright (c) 2026 [James Shinn](https://jamesshinn.com). See [LICENSE](LICENSE).
