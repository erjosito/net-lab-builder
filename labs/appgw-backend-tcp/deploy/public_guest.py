"""Bounded capture, exact fault restoration and private evidence upload on task VMs."""
import argparse
import datetime as dt
import hashlib
import json
import pathlib
import re
import sqlite3
import subprocess
import tarfile
import time

BASE = pathlib.Path("/var/lib/appgw-tcp")
ACCOUNT = "appgwtcp5b9d7d23"
CONTAINER = "evidence"


def command(args, timeout=20):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"{args[0]} failed ({result.returncode}): {result.stderr[-500:]}")
    return result.stdout


def directory(name):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,70}", name):
        raise ValueError("Invalid run name")
    return BASE / name


def save(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")


def state_path(name):
    return directory(name) / "capture-state.json"


def start(name, control_only=False):
    root = directory(name)
    root.mkdir(exist_ok=False)
    offsets = {path.name: path.stat().st_size for path in BASE.glob("public-*.jsonl")}
    unit = "appgw-snat-" + name
    expression = "tcp and (port 8080 or port 8081)"
    if control_only:
        expression += " and (tcp[tcpflags] & (tcp-syn|tcp-fin|tcp-rst) != 0)"
    interface = command(["ip", "-o", "route", "show", "default"]).split("dev ", 1)[1].split()[0]
    command([
        "systemd-run", "--quiet", "--unit", unit, "--service-type=exec",
        "--property=RuntimeMaxSec=1100", "--property=TimeoutStopSec=10",
        "--property=StandardOutput=append:" + str(root / "capture.txt"),
        "--property=StandardError=append:" + str(root / "capture.txt"),
        "/usr/bin/tcpdump", "--immediate-mode", "-U", "-i", interface,
        "-B", "16384", "-s", "256", "-w", str(root / "backend.pcap"), expression
    ])
    command(["systemctl", "is-active", unit])
    save(state_path(name), {
        "run": name, "unit": unit, "startedUtc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "offsets": offsets, "filter": expression, "snaplen": 256, "faults": []
    })
    command([
        "systemd-run", "--quiet", "--unit", unit + "-monitor", "--service-type=exec",
        "--property=RuntimeMaxSec=1100", "--property=TimeoutStopSec=10",
        "/usr/bin/python3", "/opt/appgw-tcp/public_guest.py", "monitor", "--run", name
    ])
    print("CAPTURE_STARTED=" + name, flush=True)


def monitor(name):
    pids = {
        service: int(command(["systemctl", "show", "-p", "MainPID", "--value",
                              "appgw-tcp-" + service]).strip())
        for service in ("public-a", "public-alt", "public-b")
    }
    deadline = time.monotonic() + 1080
    with (directory(name) / "host-metrics.jsonl").open("a", buffering=1) as output:
        while time.monotonic() < deadline:
            memory = {line.split(":")[0]: int(line.split()[1])
                      for line in pathlib.Path("/proc/meminfo").read_text().splitlines()}
            processes = {}
            for service, pid in pids.items():
                proc = pathlib.Path("/proc") / str(pid)
                processes[service] = {
                    "pid": pid, "alive": proc.exists(),
                    "fd": len(list((proc / "fd").iterdir())) if proc.exists() else None
                }
            output.write(json.dumps({
                "utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                "availableKiB": memory["MemAvailable"], "totalKiB": memory["MemTotal"],
                "cpu": pathlib.Path("/proc/stat").read_text().splitlines()[0],
                "load": pathlib.Path("/proc/loadavg").read_text().strip(),
                "processes": processes
            }) + "\n")
            time.sleep(5)


def restore(name):
    path = state_path(name)
    state = json.loads(path.read_text())
    for rule in state["faults"]:
        check = subprocess.run(["iptables", "-C", *rule], capture_output=True, timeout=10)
        if check.returncode == 0:
            command(["iptables", "-D", *rule])
        elif check.returncode != 1:
            raise RuntimeError("Cannot verify exact fault rule during restore")
    state["faultsRestoredUtc"] = dt.datetime.now(dt.timezone.utc).isoformat()
    save(path, state)
    print("EXACT_FAULTS_ABSENT=" + name, flush=True)


def fault(name, source, port, seconds=240):
    if not 60 <= seconds <= 720:
        raise ValueError("Fault lifetime must be between 60 and 720 seconds")
    path = state_path(name)
    state = json.loads(path.read_text())
    if state["faults"]:
        raise RuntimeError("Fault was already armed for this capture")
    sources = source.split(",")
    rules = [
        ["INPUT", "-s", prefix, "-d", "10.216.2.4", "-p", "tcp", "--dport", str(port),
         "--syn", "-m", "comment", "--comment", name, "-j", "DROP"]
        for prefix in sources
    ]
    state["faults"] = rules
    state["faultArmedUtc"] = dt.datetime.now(dt.timezone.utc).isoformat()
    save(path, state)
    try:
        command([
            "systemd-run", "--quiet", "--unit", "appgw-fault-" + name,
            f"--on-active={seconds}s", "/usr/bin/python3", "/opt/appgw-tcp/public_guest.py",
            "restore", "--run", name
        ])
        for rule in rules:
            command(["iptables", "-I", rule[0], "1", *rule[1:]])
    except (RuntimeError, subprocess.TimeoutExpired):
        restore(name)
        raise
    print("SYN_DROP_ARMED=" + json.dumps(sources), flush=True)


def upload(name, sources):
    root = directory(name)
    archive = root.with_suffix(".tar.xz")
    if archive.exists():
        raise RuntimeError("Evidence archive already exists; preserve the first attempt")
    with tarfile.open(archive, "w:xz", preset=3) as output:
        for path in sources:
            output.add(path, arcname=path.name)
    size = archive.stat().st_size
    if size > 128 * 1024 * 1024:
        raise RuntimeError("Compressed evidence exceeds bounded upload size")
    data = archive.read_bytes()
    metadata = {
        "name": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        "utc": dt.datetime.now(dt.timezone.utc).isoformat()
    }
    save(root / "archive-meta.json", metadata)
    print("ARCHIVED_FOR_AUTHENTICATED_SSH=" + json.dumps(metadata), flush=True)


def finish(name):
    root = directory(name)
    state = json.loads(state_path(name).read_text())
    try:
        time.sleep(2)
        for unit in (state["unit"], state["unit"] + "-monitor"):
            active = subprocess.run(["systemctl", "is-active", unit],
                                    capture_output=True, text=True, timeout=10)
            if active.returncode == 0:
                if unit == state["unit"]:
                    command(["systemctl", "kill", "--signal=SIGINT", unit])
                else:
                    command(["systemctl", "stop", unit])
            elif active.stdout.strip() not in ("inactive", "failed", "unknown"):
                raise RuntimeError(f"Cannot verify capture service state: {active.stdout}")
        time.sleep(2)
        running = subprocess.run(["systemctl", "is-active", state["unit"]],
                                 capture_output=True, timeout=10)
        if running.returncode == 0:
            raise RuntimeError("Capture remains active")
    finally:
        if state["faults"]:
            restore(name)
            timer = "appgw-fault-" + name + ".timer"
            timer_state = subprocess.run(
                ["systemctl", "show", "-p", "LoadState", "--value", timer],
                capture_output=True, text=True, timeout=10
            )
            loaded = timer_state.stdout.strip()
            if loaded == "loaded":
                command(["systemctl", "stop", timer])
            elif loaded != "not-found":
                raise RuntimeError(f"Unexpected restore timer state: {loaded}")
            else:
                print("Fault safety timer already absent", flush=True)
    for log_name, offset in state["offsets"].items():
        with (BASE / log_name).open("rb") as source:
            source.seek(offset)
            (root / log_name).write_bytes(source.read())
    (root / "iptables.txt").write_text(command(["iptables", "-S"]))
    (root / "sockets.txt").write_text(command(["ss", "-tan"]))
    (root / "memory.txt").write_text(pathlib.Path("/proc/meminfo").read_text())
    with sqlite3.connect(f"file:{BASE / 'ledger.sqlite'}?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        save(root / "ledger.json", [dict(row) for row in db.execute("SELECT * FROM executions")])
    stats = (root / "capture.txt").read_text()
    matched = re.search(r"(\d+) packets captured.*?(\d+) packets received by filter.*?"
                        r"(\d+) packets dropped by kernel", stats, re.S)
    if not matched:
        raise RuntimeError("Capture did not emit complete counters")
    counters = dict(zip(("captured", "received", "dropped"), map(int, matched.groups())))
    save(root / "capture-counters.json", counters)
    fields = (
        "frame.time_epoch", "ip.src", "tcp.srcport", "ip.dst", "tcp.dstport",
        "tcp.stream", "tcp.seq_raw", "tcp.ack_raw", "tcp.flags", "tcp.len",
        "tcp.window_size_value", "tcp.analysis.retransmission", "tcp.analysis.keep_alive"
    )
    arguments = ["tshark", "-n", "-r", str(root / "backend.pcap"),
                 "-T", "fields", "-E", "header=y", "-E", "separator=\t"]
    for field in fields:
        arguments.extend(("-e", field))
    (root / "tcp-events.tsv").write_text(command(arguments, timeout=120))
    upload(name, [root])
    if counters["dropped"] or counters["captured"] != counters["received"]:
        raise RuntimeError("Capture acceptance failed; original evidence preserved")
    print("CAPTURE_ACCEPTED=" + json.dumps(counters), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("start", "finish", "fault", "restore", "upload", "monitor"))
    parser.add_argument("--run", required=True)
    parser.add_argument("--source", default="20.240.253.69/32,10.216.0.0/24")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--control-only", action="store_true")
    parser.add_argument("--fault-seconds", type=int, default=240)
    parser.add_argument("--directories", nargs="+")
    args = parser.parse_args()
    if args.action == "start":
        start(args.run, args.control_only)
    elif args.action == "finish":
        finish(args.run)
    elif args.action == "fault":
        fault(args.run, args.source, args.port, args.fault_seconds)
    elif args.action == "restore":
        restore(args.run)
    elif args.action == "monitor":
        monitor(args.run)
    else:
        root = directory(args.run)
        root.mkdir(exist_ok=False)
        upload(args.run, [directory(value) for value in args.directories])
