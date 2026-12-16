"""Sanitized per-instance attribution for one experiment, using gateway access logs."""
import argparse
import collections
import json

import control as c
from public_control import close


def main(name):
    c.start("observe-" + name, allowed_mutations=[])
    workspace = json.loads((c.RUNTIME / "public-observations-workspace.stdout.json").read_text())
    query = (
        "AGWAccessLogs | where TimeGenerated > ago(8h) "
        f"| where OriginalRequestUriWithArgs contains '{name}' "
        "| project TimeGenerated, InstanceId, TransactionId, OriginalRequestUriWithArgs, "
        "HttpStatus, ServerRouted, BackendPoolName, BackendSettingName, ErrorInfo, UpstreamSourcePort"
    )
    rows = c.az(["monitor", "log-analytics", "query", "--workspace", workspace["customerId"],
                 "--analytics-query", query], name + "-instance-access", closure=True,
                timeout=180)
    if not isinstance(rows, list):
        raise RuntimeError("Unexpected access-log query output shape")
    by_trace = {row["TransactionId"].replace("-", "").lower(): row for row in rows}
    root = c.ROOT.parent / "show-output" / name
    with (root / "client.jsonl").open(encoding="utf-8") as source:
        records = [json.loads(line) for line in source]
    snapshot = next((row for row in records if row.get("kind") == "held-snapshot"), None)
    summary = {"scenario": name, "accessRows": len(rows),
               "observedInstances": sorted({row["InstanceId"] for row in rows})}
    if snapshot:
        matched = collections.defaultdict(set)
        missing = 0
        ports = collections.Counter()
        for connection in snapshot["connections"]:
            trace = (connection.get("trace") or "").replace("-", "").lower()
            row = by_trace.get(trace)
            if row is None:
                missing += 1
            else:
                matched[row["InstanceId"]].add(tuple(connection["peer"]))
                logged_port = row.get("UpstreamSourcePort")
                if logged_port is not None and int(logged_port) > 0:
                    ports["same" if int(logged_port) == connection["peer"][1] else "different"] += 1
                else:
                    ports["unavailable"] += 1
        summary.update(
            snapshotConnections=len(snapshot["connections"]), unmatchedConnections=missing,
            distinctPeerTuplesByInstance={key: len(value) for key, value in matched.items()},
            loggedVsObservedSourcePorts=dict(ports)
        )
    primary = next((row["port"] for row in records if row.get("label") == "open"), None)
    observed = collections.defaultdict(set)
    for record in records:
        if record.get("port") != primary or record.get("status") != 200:
            continue
        body = record["body"]
        row = by_trace.get((body.get("trace") or "").replace("-", "").lower())
        if row:
            observed[row["InstanceId"]].add(body["peer"][1])
    summary["sourcePortsObservedOverRun"] = {
        instance: {"count": len(ports), "minimum": min(ports), "maximum": max(ports)}
        for instance, ports in observed.items()
    }
    c.save(root / "instance-access.json", rows)
    c.save(root / "instance-summary.json", summary)
    print(json.dumps(summary, indent=2))
    close("PASS attribution query complete" if rows else "INCONCLUSIVE no matching access logs ingested yet")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    main(parser.parse_args().name)
