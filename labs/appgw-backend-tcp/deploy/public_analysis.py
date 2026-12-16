"""Analyze one restored public/private TCP experiment from its local evidence."""
import argparse
import collections
import csv
import datetime as dt
import json
import statistics

import control as c
from public_control import close


def epoch(value):
    return dt.datetime.fromisoformat(value).timestamp()


def distribution(values):
    return ({"count": len(values), "minimum": min(values),
             "median": statistics.median(values), "maximum": max(values)}
            if values else {"count": 0})


def read_lines(path):
    with path.open(encoding="utf-8") as source:
        return [json.loads(line) for line in source]


def analyze(name, kind):
    c.start("offline-analyze-" + name)
    root = c.ROOT.parent / "show-output"
    records = read_lines(root / name / "client.jsonl")
    target = root / (name + "-target")
    with (target / "tcp-events.tsv").open() as source:
        packets = list(csv.DictReader(source, delimiter="\t"))
    local = ("10.216.2.4", "8081" if kind == "syn" else "8080")
    packets = [row for row in packets if
               (row["ip.src"], row["tcp.srcport"]) == local
               or (row["ip.dst"], row["tcp.dstport"]) == local]
    for row in packets:
        row["time"] = float(row["frame.time_epoch"])
        row["flags"] = int(row["tcp.flags"], 16)
    summary = {"scenario": name, "kind": kind,
               "capture": json.loads((target / "capture-counters.json").read_text())}
    if (summary["capture"]["dropped"]
            or summary["capture"]["captured"] != summary["capture"]["received"]):
        raise RuntimeError("Lossy capture cannot establish recycling or idle timing")
    server = read_lines(target / ("public-alt.jsonl" if kind == "syn" else "public-a.jsonl"))
    if kind == "idle":
        results = {}
        for seed in (row for row in records if row.get("label") == "idle-seed"):
            identifier = seed["body"]["connection"]
            events = [row for row in server if row.get("connection") == identifier]
            response = next(row for row in events if row["event"] == "response-complete"
                            and row.get("operation") == seed["operation"])
            eof = next((row for row in events if row["event"] == "peer-eof"), None)
            peer = seed["body"]["peer"]
            stream = [row for row in packets if
                      ((row["ip.src"], row["tcp.srcport"]) == (peer[0], str(peer[1]))
                       or (row["ip.dst"], row["tcp.dstport"]) == (peer[0], str(peer[1])))
                      and row["time"] >= epoch(response["utc"])]
            fin = next((row for row in stream if row["flags"] & 1), None)
            results[seed["port"]] = {
                "responseToEofSeconds": eof["monotonic"] - response["monotonic"] if eof else None,
                "firstFinSource": fin["ip.src"] if fin else None,
                "packetsAfterFirstIdleSecondBeforeFin": sum(
                    epoch(response["utc"]) + 1 < row["time"] < fin["time"]
                    for row in stream
                ) if fin else None
            }
        summary["idle"] = results
    elif kind == "recycle":
        release = next(row for row in records if row.get("kind") == "release-start")
        retired = {tuple(peer) for peer in release["retired"]}
        teardown = {}
        old_streams = {}
        for row in packets:
            if row["time"] < epoch(release["utc"]):
                continue
            source = (row["ip.src"], int(row["tcp.srcport"]))
            destination = (row["ip.dst"], int(row["tcp.dstport"]))
            peer = source if source in retired else destination
            if peer not in retired or peer in teardown:
                continue
            gateway_first = release["mode"] == "frontend-fin"
            correct_direction = source in retired if gateway_first else destination in retired
            if correct_direction and row["flags"] & (4 if release["mode"] == "rst" else 1):
                teardown[peer] = row["time"]
                old_streams[peer] = row["tcp.stream"]
        old_isn = {}
        for row in packets:
            peer = (row["ip.src"], int(row["tcp.srcport"]))
            if (peer in old_streams and row["tcp.stream"] == old_streams[peer]
                    and row["flags"] & 2 and not row["flags"] & 16):
                old_isn[peer] = row["tcp.seq_raw"]
        reuse = {}
        for row in packets:
            peer = (row["ip.src"], int(row["tcp.srcport"]))
            if (peer in teardown and peer not in reuse and row["flags"] & 2
                    and not row["flags"] & 16 and row["time"] > teardown[peer]
                    and row["tcp.seq_raw"] != old_isn.get(peer)):
                reuse[peer] = row["time"]
        accepted = {}
        for row in server:
            peer = tuple(row["peer"]) if row.get("event") == "accept" else None
            if peer in teardown and peer not in accepted and epoch(row["utc"]) > teardown[peer]:
                accepted[peer] = epoch(row["utc"])
        summary.update(
            mode=release["mode"], retired=len(retired), observedTeardowns=len(teardown),
            newSynAfterFirstTeardownSeconds=distribution([
                value - teardown[peer] for peer, value in reuse.items()
            ]),
            acceptAfterFirstTeardownSeconds=distribution([
                value - teardown[peer] for peer, value in accepted.items()
            ]),
            replacementRequests=sum(row.get("kind") == "replacement" for row in records),
            successfulRetiredTupleReplacements=sum(
                row.get("kind") == "replacement" and row["reusedRetiredTuple"] for row in records
            ),
            eligibilityInterpretation="First observed reuse is an upper bound, not an exact platform timer."
        )
        if release["mode"] != "rst":
            both_fin, single_fin = [], []
            by_first_fin = collections.defaultdict(list)
            for peer, timestamp in reuse.items():
                directions = {}
                for row in packets:
                    if (row["tcp.stream"] == old_streams[peer] and row["flags"] & 1
                            and row["time"] < timestamp):
                        directions.setdefault(row["ip.src"], row["time"])
                if peer[0] in directions and local[0] in directions:
                    both_fin.append(timestamp - max(directions.values()))
                    first = min(directions, key=directions.get)
                    by_first_fin["gateway" if first == peer[0] else "backend"].append(
                        timestamp - min(directions.values())
                    )
                else:
                    single_fin.append(timestamp - teardown[peer])
            summary["newSynAfterBothFinDirectionsSeconds"] = distribution(both_fin)
            summary["newSynWithOnlyOneFinDirectionSeenSeconds"] = distribution(single_fin)
            summary["reuseByFirstFinSourceSeconds"] = {
                key: distribution(values) for key, values in by_first_fin.items()
            }
        access_file = root / name / "instance-access.json"
        if access_file.exists():
            access = {
                row["TransactionId"].replace("-", "").lower(): row
                for row in json.loads(access_file.read_text())
            }
            snapshot = next(row for row in records if row.get("kind") == "held-snapshot")
            original = {tuple(row["peer"]): row for row in snapshot["connections"]}
            replacements = {}
            for row in records:
                if row.get("status") == 200 and row.get("label", "").startswith("replacement-"):
                    replacements.setdefault(tuple(row["body"]["peer"]), row["body"])
            classified = collections.defaultdict(list)
            for peer, timestamp in reuse.items():
                old = access.get((original[peer].get("trace") or "").replace("-", "").lower())
                new = access.get((replacements.get(peer, {}).get("trace") or "").replace("-", "").lower())
                label = "missingLogs"
                if old and new and old.get("UpstreamSourcePort") and new.get("UpstreamSourcePort"):
                    label = ("sameLoggedUpstreamTuple" if
                             (old["InstanceId"], old["UpstreamSourcePort"]) ==
                             (new["InstanceId"], new["UpstreamSourcePort"])
                             else "differentLoggedUpstreamTuple")
                classified[label].append(timestamp - teardown[peer])
            summary["reuseByLoggedUpstreamTupleSeconds"] = {
                key: distribution(values) for key, values in classified.items()
            }
    else:
        initial = next(row for row in records if row.get("kind") == "syn-wave-end" and row["delay"] == 0)
        sequences = collections.defaultdict(dict)
        for row in packets:
            if row["tcp.dstport"] != "8081" or not row["flags"] & 2 or row["flags"] & 16:
                continue
            peer = (row["ip.src"], row["tcp.srcport"])
            state = sequences[peer].setdefault(row["tcp.seq_raw"], [row["time"], row["time"]])
            state[1] = row["time"]
        reused = [list(values.values())[:2] for values in sequences.values() if len(values) > 1]
        summary.update(
            distinctInitialSynTuples=len(sequences), tuplesWithNewIsn=len(reused),
            secondIsnAfterFirstSynSeconds=distribution([new[0] - old[0] for old, new in reused]),
            secondIsnAfterLastOldSynSeconds=distribution([new[0] - old[1] for old, new in reused]),
            secondIsnRelativeToInitialCohortEndSeconds=distribution([
                new[0] - epoch(initial["utc"]) for old, new in reused
            ]),
            backendAccepts=sum(row["event"] == "accept" for row in server),
            interpretation="New ISN distinguishes new attempts; cohort completion is not each tuple's exact release time."
        )
    c.save(root / name / "analysis-summary.json", summary)
    print(json.dumps(summary, indent=2))
    close("PASS bounded evidence analysis saved; timing observations are not contractual release guarantees")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--kind", choices=("idle", "recycle", "syn"), required=True)
    options = parser.parse_args()
    analyze(options.name, options.kind)
