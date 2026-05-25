# witr–rustnet bridge

Combine [**witr**](https://github.com/pranshuparmar/witr) (process tree / *why is this running?*) with [**rustnet**](https://github.com/domcyrus/rustnet) (live connections / *what is it talking to?*).

witr discovers which PIDs belong to a process tree (e.g. an editor and its agent children). rustnet captures network events with DPI (SNI, protocol, GeoIP). This bridge filters rustnet’s JSON log to **only that tree**.

## What you get

| Tool | Contribution |
|------|----------------|
| **witr** | Ancestry, child PIDs, static socket snapshot |
| **rustnet** | Live `new_connection` / `connection_closed` events, SNI, bandwidth |
| **Bridge** | One scoped view: “everything this app stack is doing on the network” |

Example use case: [Zed](https://zed.dev) + a Cursor ACP agent — `zed` and `cursor-agent` are separate processes with separate TCP connections; witr groups them, rustnet enriches them.

## Requirements

- [witr](https://github.com/pranshuparmar/witr) — `brew install witr` or see upstream install docs
- [rustnet](https://github.com/domcyrus/rustnet) — `cargo install rustnet-monitor` or build from source
- **Python 3** (stdlib only; no `pip install`)
- **bash**, **sudo** (rustnet packet capture runs as root)

Works on **Linux** and **macOS**.

## Install

```bash
git clone https://github.com/kemier/witr-rustnet-bridge.git
cd witr-rustnet-bridge
chmod +x witr-rustnet-pipe.sh witr_rustnet_bridge.py
```

Ensure `witr` and `rustnet` are on your `PATH`, or pass `-r /path/to/rustnet` to the shell wrapper.

## Quick start

```bash
# All-in-one: start rustnet, run witr, stream filtered events
./witr-rustnet-pipe.sh zed

# By PID
./witr-rustnet-pipe.sh --pid 327

# One-shot snapshot (no live follow)
./witr-rustnet-pipe.sh zed --snapshot

# Print a rustnet TUI filter you can paste in rustnet (press /)
./witr-rustnet-pipe.sh zed --filter-only
```

## Manual two-terminal mode

**Terminal 1** — rustnet writes JSONL:

```bash
sudo rustnet --json-log /tmp/rustnet-witr-bridge.jsonl --show-localhost
```

After the first connection appears in the log:

```bash
sudo chmod a+r /tmp/rustnet-witr-bridge.jsonl
```

**Terminal 2** — witr + bridge:

```bash
witr --pid 327 --verbose --json 2>/dev/null \
  | python3 ./witr_rustnet_bridge.py --log /tmp/rustnet-witr-bridge.jsonl
```

Or let the Python bridge call witr:

```bash
python3 ./witr_rustnet_bridge.py --witr-pid 327 --log /tmp/rustnet-witr-bridge.jsonl
```

## Options

### `witr-rustnet-pipe.sh`

| Flag | Description |
|------|-------------|
| `NAME` / `--pid N` | Root process (by name or PID) |
| `--snapshot` | Print current state and exit |
| `--json` | Output filtered rustnet events as JSONL |
| `--filter-only` | Print rustnet TUI filter expression only |
| `--no-rustnet` | witr side only; don’t start rustnet |
| `--no-witr-sockets` | Skip per-PID witr socket dump |
| `-l PATH` | JSON log path (default: `/tmp/rustnet-witr-bridge.jsonl`) |
| `-r PATH` | rustnet binary |
| `--refresh N` | Re-query witr for new children every N seconds |

### `witr_rustnet_bridge.py`

| Flag | Description |
|------|-------------|
| `--log PATH` | rustnet `--json-log` file (required) |
| `--witr-pid N` | Fetch witr tree for PID (else read witr JSON from stdin) |
| `--tail N` | Replay N recent matching events before live follow (default: 40) |
| `--snapshot` | No live follow |
| `--json` | JSONL output |
| `--filter` | rustnet filter expression only |
| `--sudo-read` | Force reading log via `sudo tail` |

## Platform notes

### macOS

- Prefer **`/tmp/rustnet-witr-bridge.jsonl`** for `--json-log`. rustnet’s Seatbelt sandbox blocks many paths under `/Users`.
- For **Zed**, use the main editor PID, not the crash-handler child. The wrapper resolves this automatically; or pass `--pid 327` explicitly.
- rustnet (root) creates the log as mode `0600`. Run `sudo chmod a+r` on the log, or let the wrapper / bridge handle it.

### Linux

- `pgrep -x nginx` usually works for simple names; the wrapper falls back to `ps` when needed.
- Optional: `sudo setcap 'cap_net_raw,cap_bpf,cap_perfmon+eip' $(which rustnet)` to avoid sudo for rustnet.

## How it fits together

```text
witr --verbose --json          rustnet --json-log
        │                              │
        │  PIDs + ancestry             │  JSONL events
        └──────────► bridge ◄──────────┘
                         │
              filtered live stream
```

The Python file **`witr_rustnet_bridge.py` is required**. The shell script is optional convenience (starts rustnet, resolves PIDs, chmods the log).

## License

Scripts are provided as-is. [witr](https://github.com/pranshuparmar/witr) and [rustnet](https://github.com/domcyrus/rustnet) have their own licenses.
