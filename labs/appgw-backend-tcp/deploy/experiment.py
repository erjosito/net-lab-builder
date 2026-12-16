"""Bounded guest experiments; all traffic and faults are synthetic and lab-local."""
import argparse
import collections
import concurrent.futures
import contextlib
import datetime as dt
import http.client
import json
import pathlib
import socket
import sqlite3
import subprocess
import time
import urllib.parse
import uuid

DATA = pathlib.Path("/var/lib/appgw-tcp")


def command(args, timeout=30, check=True):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=check)


class Experiment:
    def __init__(self, frontend, name):
        self.frontend, self.name = frontend, name
        self.directory = DATA / name
        self.directory.mkdir(exist_ok=False)
        self.log = (self.directory / "client.jsonl").open("w", buffering=1)
        self.capture = None

    def event(self, kind, **values):
        record = {"utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                  "event": kind, **values}
        self.log.write(json.dumps(record) + "\n")
        return record

    def request(self, path="/ok", method="GET", port=8080, client=None,
                body=None, timeout=50, slow_read=False):
        operation = uuid.uuid4().hex
        target = path + ("&" if "?" in path else "?") + "op=" + operation
        own = client is None
        client = client or http.client.HTTPConnection(self.frontend, port, timeout=timeout)
        started = time.monotonic()
        self.event("request-start", operation=operation, method=method, target=target, port=port)
        result = {"operation": operation, "method": method, "target": target, "port": port}
        try:
            client.request(method, target, body=body,
                           headers={"X-Lab-Operation": operation, "Host": "lab.invalid"})
            if client.sock:
                result["frontendLocal"] = client.sock.getsockname()
            response = client.getresponse()
            result["status"] = response.status
            if slow_read:
                time.sleep(8)
            data = response.read()
            result["bytes"] = len(data)
            if data.startswith(b"{"):
                result["backend"] = json.loads(data)
        except (OSError, http.client.HTTPException) as exc:
            result.update(error=type(exc).__name__, detail=str(exc))
        finally:
            if own:
                client.close()
        result["elapsed"] = round(time.monotonic() - started, 3)
        self.event("request-result", **result)
        return result

    def start_capture(self):
        interface = command(["ip", "-o", "route", "show", "default"]).stdout.split()[4]
        snaplen = "256" if self.name.startswith("concurrency") else "0"
        self.capture = subprocess.Popen(
            ["tcpdump", "--immediate-mode", "-B", "16384", "-i", interface,
             "-nn", "-s", snaplen, "-U", "-w",
             str(self.directory / "backend.pcap"), "tcp port 8080 and net 10.216.0.0/24"],
            stdout=subprocess.DEVNULL, stderr=(self.directory / "capture.txt").open("w")
        )
        time.sleep(1)
        if self.capture.poll() is not None:
            raise RuntimeError("Packet capture failed to start")

    def finish(self):
        if self.capture and self.capture.poll() is None:
            time.sleep(2)
            self.capture.send_signal(2)
            self.capture.wait(timeout=15)
        filters = {
            "tcp-events": "tcp.flags.syn == 1 || tcp.flags.fin == 1 || "
                          "tcp.flags.reset == 1 || tcp.analysis.keep_alive || "
                          "tcp.analysis.zero_window || tcp.analysis.zero_window_probe",
            "http-requests": "http.request",
        }
        for name, display in filters.items():
            display = f"ip.addr == 10.216.0.0/24 && ({display})"
            fields = ["frame.time_epoch", "tcp.stream", "ip.src", "tcp.srcport",
                      "ip.dst", "tcp.dstport", "tcp.flags", "tcp.seq_raw", "tcp.ack_raw",
                      "tcp.len", "http.request.method", "http.request.uri"]
            args = ["tshark", "-r", str(self.directory / "backend.pcap"), "-d",
                    "tcp.port==8080,http", "-Y", display, "-T", "fields"]
            for field in fields:
                args.extend(["-e", field])
            result = command(args, timeout=60)
            (self.directory / f"{name}.tsv").write_text(result.stdout)
        probes = command([
            "tshark", "-r", str(self.directory / "backend.pcap"),
            "-Y", "tcp.analysis.keep_alive || tcp.analysis.zero_window || tcp.analysis.zero_window_probe",
            "-T", "fields", "-e", "frame.time_epoch", "-e", "tcp.stream",
            "-e", "ip.src", "-e", "tcp.srcport", "-e", "tcp.dstport",
            "-e", "tcp.seq_raw", "-e", "tcp.ack_raw", "-e", "tcp.len",
            "-e", "tcp.window_size_value", "-e", "tcp.analysis.keep_alive",
            "-e", "tcp.analysis.zero_window", "-e", "tcp.analysis.zero_window_probe"
        ], timeout=60)
        (self.directory / "tcp-probes.tsv").write_text(probes.stdout)
        with sqlite3.connect(DATA / "ledger.sqlite") as db:
            rows = db.execute("SELECT operation,backend,connection,method,timestamp "
                              "FROM executions").fetchall()
        (self.directory / "ledger.json").write_text(json.dumps(rows, indent=2))
        for name in ("A", "B"):
            (self.directory / f"{name}.jsonl").write_bytes((DATA / f"{name}.jsonl").read_bytes())
        self.log.close()
        events = [json.loads(line) for line in (
            self.directory / "client.jsonl").read_text().splitlines()]
        results = [event for event in events if event["event"] == "request-result"]
        operations = {event["operation"] for event in results}
        executions = [row for row in rows if row[0] in operations]
        counts = collections.Counter(row[0] for row in executions)
        connections = collections.Counter(
            event["backend"]["connection"] for event in results if "backend" in event
        )
        keepalives = command(["tshark", "-r", str(self.directory / "backend.pcap"),
                              "-Y", "ip.addr == 10.216.0.0/24 && tcp.analysis.keep_alive",
                              "-T", "fields",
                              "-e", "ip.src", "-e", "tcp.stream"]).stdout.splitlines()
        summary = {
            "scenario": self.name, "requests": len(results),
            "statuses": dict(collections.Counter(str(event.get("status", event.get("error")))
                                                 for event in results)),
            "distinctBackendConnections": len(connections),
            "maximumRequestsOnOneConnection": max(connections.values(), default=0),
            "executionCount": len(executions),
            "duplicateOperations": {key: value for key, value in counts.items() if value > 1},
            "observedKeepalivePacketsBySource": dict(collections.Counter(
                line.split("\t")[0] for line in keepalives)),
            "captureCounters": (self.directory / "capture.txt").read_text().strip(),
            "requestTimings": [{"status": event.get("status", event.get("error")),
                               "elapsed": event["elapsed"],
                               "method": event.get("method"),
                               "target": event.get("target"),
                               "port": event.get("port")} for event in results],
            "idleEvents": [event for event in events if event["event"] in (
                "idle-start", "idle-end", "all-seeded-closed")],
        }
        (self.directory / "summary.json").write_text(json.dumps(summary, indent=2))
        compact = {key: value for key, value in summary.items() if key != "requestTimings"}
        print("SUMMARY=" + json.dumps(compact), flush=True)
        print("CAPTURE_FINALIZED=" + self.name, flush=True)

    def baseline(self):
        for control in (9090, 9091):
            connection = http.client.HTTPConnection("127.0.0.1", control, timeout=5)
            connection.request("GET", "/?healthy=1")
            response = connection.getresponse()
            response.read()
            connection.close()
            if response.status != 200:
                raise RuntimeError("Health restore failed")
        for _ in range(2):
            result = self.request(port=8081)
            if result.get("status") != 200:
                raise RuntimeError(f"Baseline request failed: {result}")

    def reuse(self):
        self.baseline()
        with contextlib.closing(http.client.HTTPConnection(self.frontend, 8080, timeout=30)) as client:
            for gap in (0, 1, 5, 15, 30, 60, 120, 240):
                time.sleep(gap)
                self.event("idle-gap", seconds=gap)
                self.request(client=client)
        for _ in range(6):
            self.request()
        for port in (8080, 8082):
            with contextlib.closing(http.client.HTTPConnection(self.frontend, port, timeout=30)) as client:
                for _ in range(5):
                    self.request(client=client, port=port)
        self.baseline()

    def faults(self):
        self.baseline()
        for attempt in range(4):
            with contextlib.closing(http.client.HTTPConnection(self.frontend, 8080, timeout=40)) as client:
                seed = self.request(client=client)
                if seed.get("status") != 200:
                    raise RuntimeError("Failed to establish stale-flow baseline")
                source, port = seed["backend"]["peer"]
                rules = [
                    ["INPUT", "-s", source, "-d", "10.216.1.4", "-p", "tcp",
                     "--sport", str(port), "--dport", "8080", "-j", "DROP"],
                    ["OUTPUT", "-d", source, "-s", "10.216.1.4", "-p", "tcp",
                     "--dport", str(port), "--sport", "8080", "-j", "DROP"]
                ]
                installed = []
                try:
                    for rule in rules:
                        command(["iptables", "-I", *rule])
                        installed.append(rule)
                    self.event("stale-flow-drop", source=source, port=port,
                               connection=seed["backend"]["connection"], attempt=attempt)
                    self.request(client=client)
                finally:
                    for rule in reversed(installed):
                        command(["iptables", "-D", *rule])
                    self.event("fault-restored", attempt=attempt)
        for fault in ("REJECT", "DROP"):
            rule = ["INPUT", "-s", "10.216.0.0/24", "-d", "10.216.1.4",
                    "-p", "tcp", "--dport", "8080", "--syn", "-j", fault]
            if fault == "REJECT":
                rule.extend(["--reject-with", "tcp-reset"])
            command(["iptables", "-I", *rule])
            try:
                self.event("syn-fault", kind_of_fault=fault)
                self.request(port=8082)
                for _ in range(3):
                    self.request(port=8081)
            finally:
                command(["iptables", "-D", *rule])
                self.event("syn-fault-restored", kind_of_fault=fault)
        self.baseline()

    def syn_deadline(self):
        self.baseline()
        rule = ["INPUT", "-s", "10.216.0.0/24", "-d", "10.216.1.4",
                "-p", "tcp", "--dport", "8080", "--syn", "-j", "DROP"]
        command(["iptables", "-I", *rule])
        try:
            self.event("syn-fault", kind_of_fault="DROP", client_deadline_seconds=140)
            self.request(port=8082, timeout=140)
            counters = command(["iptables", "-L", "INPUT", "-n", "-v", "-x"]).stdout
            self.event("fault-counters", output=counters)
        finally:
            command(["iptables", "-D", *rule])
            self.event("syn-fault-restored", kind_of_fault="DROP")
        self.baseline()

    def syn_deadline_confirmed(self):
        self.syn_deadline()

    def idle(self):
        self.baseline()
        identifiers = set()
        with contextlib.closing(http.client.HTTPConnection(self.frontend, 8080, timeout=30)) as client:
            for _ in range(12):
                result = self.request(client=client)
                if result.get("status") != 200:
                    raise RuntimeError("Idle seed request failed")
                identifiers.add(result["backend"]["connection"])
        self.event("idle-start", seeded=sorted(identifiers), maximum_seconds=900)
        started = time.monotonic()
        while time.monotonic() - started < 900:
            time.sleep(10)
            events = [json.loads(line) for line in (DATA / "A.jsonl").read_text().splitlines()]
            closed = {e["connection"] for e in events if e["event"] == "closed"}
            if identifiers.issubset(closed):
                self.event("all-seeded-closed", elapsed=time.monotonic() - started)
                time.sleep(30)
                break
        self.event("idle-end", elapsed=time.monotonic() - started)
        self.baseline()

    def failure_trials(self):
        self.baseline()
        for method in ("GET", "POST"):
            for endpoint in ("/execute", "/execute-rst", "/execute-fin", "/close"):
                for _ in range(2):
                    self.request(endpoint, method=method, port=8081,
                                 body=b"synthetic-operation" if method == "POST" else None)
        self.baseline()

    def failures(self):
        self.failure_trials()

    def failures_corrected(self):
        self.failure_trials()

    def stalls(self):
        self.baseline()
        for endpoint in ("/delay?seconds=5", "/delay?seconds=25",
                         "/stream?chunks=6&interval=6", "/slow-read?seconds=5"):
            self.request(endpoint, method="POST", body=b"x" * 4096)
            self.request("/ok")
        self.baseline()

    def concurrency(self):
        self.baseline()
        self.request("/slow-read?seconds=8", method="POST", body=b"x" * (8 * 1024 * 1024))
        self.request("/large?chunks=8192", slow_read=True)
        for clients in (1, 4, 16):
            self.event("concurrency-start", clients=clients)
            with concurrent.futures.ThreadPoolExecutor(max_workers=clients) as executor:
                list(executor.map(lambda _: self.request("/delay?seconds=1", port=8081),
                                  range(clients * 2)))
        time.sleep(60)
        self.baseline()

    def concurrency_corrected(self):
        self.concurrency()

    def health(self):
        self.baseline()
        connection = http.client.HTTPConnection("127.0.0.1", 9090, timeout=5)
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        inflight = executor.submit(self.request, "/stream?chunks=8&interval=4", port=8082)
        time.sleep(2)
        try:
            connection.request("GET", "/?healthy=0")
            response = connection.getresponse()
            response.read()
            self.event("health-disabled", backend="A", status=response.status)
            for _ in range(9):
                self.request(port=8081)
                time.sleep(5)
        finally:
            connection.close()
            self.baseline()
            inflight.result(timeout=50)
            executor.shutdown(wait=True)
        for _ in range(8):
            self.request(port=8081)
            time.sleep(5)
        for port in (8080, 8082):
            for _ in range(6):
                self.request(port=port)
            with contextlib.closing(http.client.HTTPConnection(self.frontend, port, timeout=30)) as client:
                for _ in range(6):
                    self.request(client=client, port=port)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--frontend", required=True)
    parser.add_argument("--scenario", choices=[
        "reuse", "idle", "failures", "failures_corrected", "faults", "syn_deadline",
        "syn_deadline_confirmed", "stalls",
        "concurrency", "concurrency_corrected", "health"
    ], required=True)
    args = parser.parse_args()
    experiment = Experiment(args.frontend, args.scenario)
    try:
        experiment.start_capture()
        getattr(experiment, args.scenario)()
    finally:
        experiment.finish()
