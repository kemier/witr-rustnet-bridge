#!/usr/bin/env bash
set -euo pipefail

# Combine witr (process tree / why) with rustnet (live network / what).
#
# witr discovers the PID tree for a root process (e.g. zed + cursor-agent).
# rustnet writes connection events to --json-log; this script filters that
# stream to only PIDs in the witr tree.
#
# Prerequisites:
#   brew install witr          # or https://github.com/pranshuparmar/witr
#   cargo build --release      # or rustnet on PATH
#   python3                    # stdlib only (witr_rustnet_bridge.py)
#
# Usage:
#   ./witr-rustnet-pipe.sh zed
#   ./witr-rustnet-pipe.sh --pid 327
#   ./witr-rustnet-pipe.sh zed --snapshot
#   ./witr-rustnet-pipe.sh zed --filter-only
#   ./witr-rustnet-pipe.sh zed --json
#
# Manual two-terminal mode (no auto-start rustnet):
#   Terminal 1:
#     sudo /path/to/rustnet --json-log /tmp/rustnet-witr-bridge.jsonl --show-localhost
#     # log file is created on the FIRST connection event; generate traffic if empty
#     sudo chmod a+r /tmp/rustnet-witr-bridge.jsonl
#   Terminal 2:
#     witr --pid 327 --verbose --json 2>/dev/null \\
#       | python3 ./witr_rustnet_bridge.py --log /tmp/rustnet-witr-bridge.jsonl
#   Avoid ~/.cache/... on macOS unless the directory exists AND rustnet sandbox
#   allows that path; /tmp is the simplest choice.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BRIDGE="${SCRIPT_DIR}/witr_rustnet_bridge.py"

ROOT_NAME=""
ROOT_PID=""
RUSTNET_BIN=""
LOG_FILE=""
REFRESH=10
SNAPSHOT=0
JSON_OUT=0
FILTER_ONLY=0
NO_RUSTNET=0
SHOW_WITR_SOCKETS=1

usage() {
  sed -n '2,26p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage 0 ;;
    -n|--name) ROOT_NAME="$2"; shift 2 ;;
    -p|--pid) ROOT_PID="$2"; shift 2 ;;
    -r|--rustnet) RUSTNET_BIN="$2"; shift 2 ;;
    -l|--log) LOG_FILE="$2"; shift 2 ;;
    --refresh) REFRESH="$2"; shift 2 ;;
    --snapshot) SNAPSHOT=1; shift ;;
    --json) JSON_OUT=1; shift ;;
    --filter-only) FILTER_ONLY=1; shift ;;
    --no-rustnet) NO_RUSTNET=1; shift ;;
    --no-witr-sockets) SHOW_WITR_SOCKETS=0; shift ;;
    --) shift; break ;;
    -*) echo "unknown option: $1" >&2; usage 1 ;;
    *)
      if [[ -z "$ROOT_NAME" && -z "$ROOT_PID" ]]; then
        ROOT_NAME="$1"
      else
        echo "unexpected argument: $1" >&2; usage 1
      fi
      shift
      ;;
  esac
done

resolve_root_pid() {
  local name="$1"
  local pid ppid cmd bin

  # macOS pgrep -x/-f often returns only the crash-handler child, not the
  # main GUI process. Prefer ps: launchd (PPID 1) child whose basename matches.
  while read -r pid ppid cmd; do
    [[ -z "$pid" ]] && continue
    [[ "$cmd" == *crash-handler* ]] && continue
    bin=$(printf '%s\n' "$cmd" | awk '{print $1}')
    if [[ "$ppid" == "1" && "$(basename "$bin")" == "$name" ]]; then
      echo "$pid"
      return 0
    fi
  done < <(ps -axo pid=,ppid=,command= 2>/dev/null)

  # Any process whose executable basename matches (skip crash-handler).
  while read -r pid cmd; do
    [[ -z "$pid" ]] && continue
    [[ "$cmd" == *crash-handler* ]] && continue
    bin=$(printf '%s\n' "$cmd" | awk '{print $1}')
    if [[ "$(basename "$bin")" == "$name" ]]; then
      echo "$pid"
      return 0
    fi
  done < <(ps -axo pid=,command= 2>/dev/null)

  # Crash-handler only → use its parent (e.g. zed 328 → 327).
  while read -r pid cmd; do
    [[ -z "$pid" ]] && continue
    if [[ "$cmd" == *crash-handler* && "$cmd" == *"$name"* ]]; then
      ppid=$(ps -p "$pid" -o ppid= 2>/dev/null | tr -d ' ')
      if [[ -n "$ppid" && "$ppid" -gt 1 ]]; then
        echo "$ppid"
        return 0
      fi
    fi
  done < <(ps -axo pid=,command= 2>/dev/null)

  # Last resort: pgrep (Linux / simple process names).
  for pid in $(pgrep -x "$name" 2>/dev/null); do
    cmd="$(ps -p "$pid" -o command= 2>/dev/null || true)"
    if [[ "$cmd" != *crash-handler* ]]; then
      echo "$pid"
      return 0
    fi
  done
  for pid in $(pgrep -f "$name" 2>/dev/null); do
    cmd="$(ps -p "$pid" -o command= 2>/dev/null || true)"
    if [[ "$cmd" != *crash-handler* ]]; then
      echo "$pid"
      return 0
    fi
  done

  return 1
}

if [[ -z "$ROOT_PID" ]]; then
  if [[ -z "$ROOT_NAME" ]]; then
    echo "error: provide a process name or --pid" >&2
    usage 1
  fi
  ROOT_PID="$(resolve_root_pid "$ROOT_NAME" || true)"
  if [[ -z "$ROOT_PID" ]]; then
    echo "error: no running process matched '$ROOT_NAME'" >&2
    echo "hint: is the app running? try: ps -ax | grep -i '$ROOT_NAME'" >&2
    echo "      or pass the main PID: ./witr-rustnet-pipe.sh --pid <pid>" >&2
    exit 1
  fi
  echo "Using root PID $ROOT_PID for '$ROOT_NAME'" >&2
fi

# Explicit --pid may still point at a crash-handler child; bridge normalizes too.
if ps -p "$ROOT_PID" -o command= 2>/dev/null | grep -q crash-handler; then
  PARENT_PID="$(ps -p "$ROOT_PID" -o ppid= 2>/dev/null | tr -d ' ')"
  if [[ -n "$PARENT_PID" && "$PARENT_PID" -gt 1 ]]; then
    echo "note: pid $ROOT_PID is crash-handler; using parent $PARENT_PID" >&2
    ROOT_PID="$PARENT_PID"
  fi
fi

if ! command -v witr >/dev/null 2>&1; then
  echo "error: witr not found (brew install witr)" >&2
  exit 1
fi

if [[ ! -f "$BRIDGE" ]]; then
  echo "error: missing $BRIDGE" >&2
  exit 1
fi

if [[ -z "$RUSTNET_BIN" ]]; then
  if command -v rustnet >/dev/null 2>&1; then
    RUSTNET_BIN="$(command -v rustnet)"
  else
    echo "error: rustnet not found (install rustnet-monitor or pass -r /path/to/rustnet)" >&2
    exit 1
  fi
fi

if [[ -z "$LOG_FILE" ]]; then
  # /tmp works with macOS Seatbelt; ~/.cache often fails if the dir is missing.
  LOG_FILE="/tmp/rustnet-witr-bridge.jsonl"
fi
mkdir -p "$(dirname "$LOG_FILE")"
if [[ -w "$LOG_FILE" || ! -e "$LOG_FILE" ]]; then
  : > "$LOG_FILE" 2>/dev/null || true
  chmod 666 "$LOG_FILE" 2>/dev/null || true
fi

RN_PID=""
cleanup() {
  if [[ -n "$RN_PID" ]] && kill -0 "$RN_PID" 2>/dev/null; then
    kill "$RN_PID" 2>/dev/null || true
    wait "$RN_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

bridge_args=(--log "$LOG_FILE" --refresh "$REFRESH")
[[ "$SNAPSHOT" -eq 1 ]] && bridge_args+=(--snapshot)
[[ "$JSON_OUT" -eq 1 ]] && bridge_args+=(--json)
[[ "$FILTER_ONLY" -eq 1 ]] && bridge_args+=(--filter)

if [[ "$FILTER_ONLY" -eq 1 ]]; then
  exec python3 "$BRIDGE" --witr-pid "$ROOT_PID" "${bridge_args[@]}"
fi

if [[ "$NO_RUSTNET" -eq 0 ]]; then
  if pgrep -f "rustnet.*${LOG_FILE}" >/dev/null 2>&1; then
    echo "rustnet already logging to $LOG_FILE (reusing)" >&2
  else
    echo "Starting rustnet: $RUSTNET_BIN --json-log $LOG_FILE --show-localhost" >&2
    if [[ "$(id -u)" -eq 0 ]]; then
      "$RUSTNET_BIN" --json-log "$LOG_FILE" --show-localhost 2>/dev/null &
    else
      sudo "$RUSTNET_BIN" --json-log "$LOG_FILE" --show-localhost 2>/dev/null &
    fi
    RN_PID=$!
  fi
  # Give rustnet time to create the log file and attach capture.
  for _ in $(seq 1 20); do
    [[ -f "$LOG_FILE" ]] && break
    sleep 0.25
  done
  if [[ -f "$LOG_FILE" ]] && ! [[ -r "$LOG_FILE" ]]; then
    echo "Making log readable: sudo chmod a+r $LOG_FILE" >&2
    sudo chmod a+r "$LOG_FILE"
  fi
fi

if [[ "$SHOW_WITR_SOCKETS" -eq 1 ]]; then
  echo "=== witr per-PID sockets ===" >&2
  TREE_PIDS=()
  while IFS= read -r pid; do
    [[ -n "$pid" ]] && TREE_PIDS+=("$pid")
  done < <(
    witr --pid "$ROOT_PID" --verbose --json 2>/dev/null \
      | python3 -c '
import json, sys
d = json.load(sys.stdin)
pids = {d["Process"]["PID"]}
for c in d.get("Children") or []:
    if c.get("Command") not in ("", "<defunct>"):
        pids.add(c["PID"])
for pid in sorted(pids):
    print(pid)
'
  )
  for pid in "${TREE_PIDS[@]}"; do
    echo "--- pid $pid ---" >&2
    witr --pid "$pid" --no-color 2>/dev/null | sed -n '/^Sockets/,/^$/p' >&2 || true
  done
  echo >&2
fi

exec python3 "$BRIDGE" --witr-pid "$ROOT_PID" "${bridge_args[@]}"
