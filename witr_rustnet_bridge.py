#!/usr/bin/env python3
"""
Bridge witr process-tree JSON to a filtered rustnet --json-log stream.

witr answers *why* a process tree exists and which PIDs belong together.
rustnet answers *what* those PIDs are doing on the network (live, with DPI).

Usage (stdin = witr JSON):
    witr --pid 327 --verbose --json 2>/dev/null \\
      | python3 ./witr_rustnet_bridge.py --log /tmp/rustnet.jsonl

Usage (fetch tree itself):
    python3 ./witr_rustnet_bridge.py --witr-pid 327 --log /tmp/rustnet.jsonl

Modes:
    default     Print human-readable live events for tree PIDs
    --json      Print filtered rustnet JSONL lines
    --snapshot  Print witr summary + current log tail, then exit
    --filter    Print a rustnet TUI filter expression and exit
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


DEFUNCT = "<defunct>"


@dataclass
class TreeEntry:
    pid: int
    command: str
    parent_pid: int | None = None
    ancestry: list[str] = field(default_factory=list)


@dataclass
class ProcessTree:
    root_pid: int
    root_command: str
    ancestry: list[tuple[int, str]]
    entries: dict[int, TreeEntry]

    @property
    def pids(self) -> set[int]:
        return set(self.entries)

    def rustnet_filter(self) -> str:
        """Build a rustnet Overview filter from process command tokens."""
        tokens: set[str] = set()
        for entry in self.entries.values():
            cmd = entry.command.strip()
            if not cmd or cmd == DEFUNCT:
                continue
            base = Path(cmd).name
            if base:
                tokens.add(re.escape(base))
            # Also keep short names like "zed" from full paths.
            if "/" in cmd:
                tokens.add(re.escape(Path(cmd).stem))
        if not tokens:
            return f"process:/{self.root_pid}/"
        inner = "|".join(sorted(tokens, key=str.lower))
        return f"process:/({inner})/i"


def _command_label(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw or raw == DEFUNCT:
        return DEFUNCT
    return Path(raw).name or raw


def parse_witr_tree(payload: dict[str, Any]) -> ProcessTree:
    proc = payload["Process"]
    root_pid = int(proc["PID"])
    root_cmd = proc.get("Command") or proc.get("Cmdline") or "unknown"

    ancestry: list[tuple[int, str]] = []
    for node in payload.get("Ancestry") or []:
        ancestry.append((int(node["PID"]), node.get("Command") or "?"))

    entries: dict[int, TreeEntry] = {
        root_pid: TreeEntry(
            pid=root_pid,
            command=root_cmd,
            parent_pid=int(proc["PPID"]) if proc.get("PPID") is not None else None,
            ancestry=[f"{p}:{c}" for p, c in ancestry],
        )
    }

    for child in payload.get("Children") or []:
        cmd = child.get("Command") or child.get("Cmdline") or ""
        if not cmd or cmd == DEFUNCT:
            continue
        pid = int(child["PID"])
        entries[pid] = TreeEntry(
            pid=pid,
            command=cmd,
            parent_pid=int(child["PPID"]) if child.get("PPID") is not None else root_pid,
            ancestry=[*(entries[root_pid].ancestry), f"{root_pid}:{root_cmd}"],
        )

    return ProcessTree(
        root_pid=root_pid,
        root_command=root_cmd,
        ancestry=ancestry,
        entries=entries,
    )


def load_witr_tree_from_stdin() -> ProcessTree:
    payload = json.load(sys.stdin)
    return parse_witr_tree(payload)


def _witr_payload(pid: int, witr_bin: str) -> dict[str, Any]:
    proc = subprocess.run(
        [witr_bin, "--pid", str(pid), "--verbose", "--json"],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode not in (0, 1):
        raise RuntimeError(
            f"witr failed (exit {proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
        )
    stdout = proc.stdout.strip()
    if not stdout:
        raise RuntimeError(f"witr produced no output for pid {pid}")
    return json.loads(stdout)


def normalize_root_pid(pid: int, witr_bin: str = "witr") -> int:
    """Prefer the main app PID over helper children (e.g. zed crash-handler)."""
    payload = _witr_payload(pid, witr_bin)
    proc = payload.get("Process") or {}
    cmdline = " ".join(
        part for part in (proc.get("Cmdline"), proc.get("Command")) if part
    )
    if "crash-handler" in cmdline:
        parent = proc.get("PPID")
        if parent is not None and int(parent) > 1:
            print(
                f"note: pid {pid} is a crash-handler; using parent pid {parent}",
                file=sys.stderr,
            )
            return int(parent)
    return pid


def fetch_witr_tree(pid: int, witr_bin: str = "witr") -> ProcessTree:
    pid = normalize_root_pid(pid, witr_bin)
    return parse_witr_tree(_witr_payload(pid, witr_bin))


def print_witr_summary(tree: ProcessTree, file: Any = sys.stderr) -> None:
    chain = " → ".join(f"{cmd} ({pid})" for pid, cmd in tree.ancestry)
    chain = f"{chain} → {_command_label(tree.root_command)} ({tree.root_pid})" if chain else (
        f"{_command_label(tree.root_command)} ({tree.root_pid})"
    )
    print("=== witr process tree ===", file=file)
    print(f"Ancestry: {chain}", file=file)
    print(f"Tree PIDs ({len(tree.pids)}):", file=file)
    for pid in sorted(tree.pids):
        entry = tree.entries[pid]
        parent = entry.parent_pid
        parent_note = f"  parent={parent}" if parent is not None else ""
        print(f"  {pid:>6}  {_command_label(entry.command)}{parent_note}", file=file)

    print("\n=== witr socket snapshot ===", file=file)
    # Per-PID socket details require a witr call per PID; the root payload may
    # include Process.Sockets only. The shell wrapper optionally prints those.


def format_event_human(event: dict[str, Any], tree: ProcessTree) -> str:
    pid = event.get("pid")
    proc = event.get("process_name") or "?"
    if pid is not None and int(pid) in tree.entries:
        label = _command_label(tree.entries[int(pid)].command)
        if label != proc:
            proc = f"{proc}/{label}"
    dst_ip = event.get("destination_ip") or "?"
    dst_port = event.get("destination_port")
    dst_host = event.get("destination_hostname") or ""
    remote = f"{dst_host or dst_ip}:{dst_port}" if dst_port is not None else str(dst_host or dst_ip)
    src_ip = event.get("source_ip") or "?"
    src_port = event.get("source_port")
    local = f"{src_ip}:{src_port}" if src_port is not None else str(src_ip)
    state = event.get("event") or event.get("state") or "?"
    sni = event.get("dpi_domain") or ""
    proto = event.get("dpi_protocol") or event.get("protocol") or ""
    geo = event.get("geoip_country_code") or ""
    parts = [
        f"{pid or '?':>6}",
        f"{proc:<22}",
        f"{state:<18}",
        f"{remote}",
    ]
    if sni:
        parts.append(f"sni={sni}")
    if proto:
        parts.append(f"app={proto}")
    if geo:
        parts.append(f"geo={geo}")
    parts.append(f"local={local}")
    return "  ".join(parts)


def read_log_lines(log_path: Path, sudo_read: bool = False) -> list[str]:
    if not log_path.exists():
        return []
    if sudo_read or not log_is_readable(log_path):
        if not try_sudo_chmod_readable(log_path):
            proc = subprocess.run(
                ["sudo", "cat", str(log_path)],
                check=False,
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                return []
            return [ln for ln in proc.stdout.splitlines() if ln.strip()]
    return [ln for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def replay_recent_events(
    log_path: Path,
    tree: ProcessTree,
    tail: int,
    sudo_read: bool,
) -> list[dict[str, Any]]:
    if tail <= 0:
        return []
    matched: list[dict[str, Any]] = []
    for line in read_log_lines(log_path, sudo_read=sudo_read):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        pid = event.get("pid")
        if pid is not None and int(pid) in tree.pids:
            matched.append(event)
    return matched[-tail:]


def emit_event(event: dict[str, Any], tree: ProcessTree, args: argparse.Namespace) -> None:
    if args.json:
        print(json.dumps(event), flush=True)
    else:
        print(format_event_human(event, tree), flush=True)


def log_is_readable(log_path: Path) -> bool:
    return log_path.exists() and os.access(log_path, os.R_OK)


def try_sudo_chmod_readable(log_path: Path) -> bool:
    if log_is_readable(log_path):
        return True
    if not log_path.exists():
        return False
    try:
        subprocess.run(
            ["sudo", "chmod", "a+r", str(log_path)],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return False
    return log_is_readable(log_path)


def iter_log_lines(log_path: Path, follow: bool, sudo_read: bool = False):
    """Yield JSONL lines from the rustnet log, using sudo tail when needed."""
    use_sudo = sudo_read
    if log_path.exists() and not log_is_readable(log_path):
        if try_sudo_chmod_readable(log_path):
            print(f"note: made log readable: {log_path}", file=sys.stderr)
        else:
            use_sudo = True

    if use_sudo:
        if not log_path.exists():
            return
        print(
            f"note: reading {log_path} via sudo tail (root-owned mode 0600)",
            file=sys.stderr,
        )
        cmd = ["sudo", "tail", "-n", "+1"]
        if follow:
            cmd.append("-F")
        cmd.append(str(log_path))
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                line = line.strip()
                if line:
                    yield line
                if not follow:
                    break
        finally:
            proc.terminate()
            proc.wait(timeout=2)
        return

    with log_path.open("r", encoding="utf-8") as handle:
        if follow:
            handle.seek(0, 2)
        while True:
            line = handle.readline()
            if line:
                line = line.strip()
                if line:
                    yield line
            elif not follow:
                break
            else:
                time.sleep(0.15)


def run(args: argparse.Namespace) -> int:
    if args.witr_pid is not None:
        tree = fetch_witr_tree(args.witr_pid, args.witr_bin)
    else:
        tree = load_witr_tree_from_stdin()

    if args.filter:
        print(tree.rustnet_filter())
        return 0

    print_witr_summary(tree)

    log_path = Path(args.log)
    if not log_path.exists():
        print(
            f"Waiting for rustnet log: {log_path}\n"
            "Notes:\n"
            "  • rustnet creates this file on the FIRST connection event (not at startup)\n"
            "  • generate traffic (browse, curl) if it stays empty\n"
            "  • parent directory must exist: mkdir -p $(dirname logpath)\n"
            "  • on macOS prefer /tmp/... over ~/.cache/... for --json-log\n"
            "  • after rustnet writes: sudo chmod a+r <logpath>\n"
            "Start rustnet with:\n"
            f"  sudo rustnet --json-log {log_path} --show-localhost",
            file=sys.stderr,
        )
        if args.snapshot:
            return 1
    else:
        print("\n=== rustnet events (tree-filtered) ===", file=sys.stderr)

    if not args.snapshot and log_path.exists() and args.tail > 0:
        recent = replay_recent_events(log_path, tree, args.tail, args.sudo_read)
        if recent:
            print(
                f"\n--- recent ({len(recent)} events, --tail {args.tail}) ---",
                file=sys.stderr,
            )
            for event in recent:
                emit_event(event, tree, args)
        else:
            print(
                "\n(no matching events in log yet — generate traffic in Zed)",
                file=sys.stderr,
            )
        print("\n--- live (new events) ---", file=sys.stderr)

    last_refresh = time.monotonic()
    seen: set[str] = set()
    if not args.snapshot:
        seen = {
            json.dumps(ev, sort_keys=True)
            for ev in replay_recent_events(log_path, tree, args.tail, args.sudo_read)
        }

    while True:
        if args.refresh > 0 and time.monotonic() - last_refresh >= args.refresh:
            try:
                tree = fetch_witr_tree(tree.root_pid, args.witr_bin)
                print(
                    f"\n[refresh] tree PIDs: {sorted(tree.pids)}",
                    file=sys.stderr,
                )
            except OSError as exc:
                print(f"[refresh] witr failed: {exc}", file=sys.stderr)
            last_refresh = time.monotonic()

        if not log_path.exists():
            if args.snapshot:
                break
            time.sleep(0.25)
            continue

        # Re-open each outer-loop pass so follow mode survives log rotation
        # and permission changes; inner generator exits when follow=False.
        try:
            line_iter = iter_log_lines(
                log_path, follow=not args.snapshot, sudo_read=args.sudo_read
            )
            for line in line_iter:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue

                pid = event.get("pid")
                if pid is None or int(pid) not in tree.pids:
                    continue

                key = json.dumps(event, sort_keys=True)
                if not args.snapshot and key in seen:
                    continue
                seen.add(key)

                emit_event(event, tree, args)

            if args.snapshot:
                break
        except PermissionError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        except subprocess.SubprocessError as exc:
            print(f"error reading log: {exc}", file=sys.stderr)
            return 1

        if args.snapshot:
            break
        time.sleep(0.25)

    print(f"\nrustnet TUI filter: {tree.rustnet_filter()}", file=sys.stderr)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--log",
        required=True,
        help="Path to rustnet --json-log JSONL file",
    )
    parser.add_argument(
        "--witr-pid",
        type=int,
        help="Fetch witr tree for this PID instead of reading witr JSON from stdin",
    )
    parser.add_argument(
        "--witr-bin",
        default="witr",
        help="witr executable (default: witr)",
    )
    parser.add_argument(
        "--refresh",
        type=float,
        default=10.0,
        help="Re-query witr for new children every N seconds (0 = disable)",
    )
    parser.add_argument(
        "--snapshot",
        action="store_true",
        help="Print current state and exit (do not follow the log)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit filtered rustnet events as JSON lines",
    )
    parser.add_argument(
        "--tail",
        type=int,
        default=40,
        help="In live mode, replay this many recent matching events before following (0=skip)",
    )
    parser.add_argument(
        "--sudo-read",
        action="store_true",
        help="Read the rustnet log via sudo tail (auto-enabled if chmod fails)",
    )
    parser.add_argument(
        "--filter",
        action="store_true",
        help="Print rustnet filter expression only",
    )
    args = parser.parse_args()

    if args.witr_pid is None and args.filter and sys.stdin.isatty():
        parser.error("--filter requires --witr-pid or witr JSON on stdin")

    try:
        return run(args)
    except KeyboardInterrupt:
        return 130
    except (json.JSONDecodeError, KeyError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
