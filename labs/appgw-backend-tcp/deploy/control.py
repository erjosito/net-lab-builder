"""Lease-scoped commands and private runtime inventory for this lab."""
import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import time

ROOT = pathlib.Path(__file__).resolve().parent
RUNTIME = ROOT / ".runtime-control"
LEASE = RUNTIME / "lease.json"
SUBSCRIPTION = (
    json.loads((RUNTIME / "inventory.json").read_text())["subscription"]
    if (RUNTIME / "inventory.json").exists() else os.environ.get("AZURE_SUBSCRIPTION_ID")
)
RG = "rg-appgw-tcp-20261216-5b9d7d23"
RUN_ID = "appgw-tcp-20261216-5b9d7d23"
TAGS = {"lab": "true", "created_by": "copilot-lab", "run_id": RUN_ID}


def now():
    return dt.datetime.now(dt.timezone.utc)


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def start(objective, recovery=False, allowed_mutations=None):
    RUNTIME.mkdir(exist_ok=True)
    if (RUNTIME / "STOP").exists():
        raise RuntimeError("STOP exists; explicit recovery authorization required")
    if LEASE.exists():
        previous = json.loads(LEASE.read_text())
        allowed = ("completed", "rolled-back", "blocked") if recovery else (
            "completed", "rolled-back"
        )
        if previous["state"] not in allowed:
            raise RuntimeError("Previous lease is not closed")
        child = RUNTIME / "child-process.json"
        if child.exists() and json.loads(child.read_text())["state"] != "terminated":
            raise RuntimeError("Previous command is not confirmed terminated")
        save(RUNTIME / (previous["taskId"] + ".lease.json"), previous)
    timestamp = now()
    offline = objective.startswith("offline-")
    read_only = allowed_mutations == []
    duration = 45 if offline else 30 if read_only else 60
    max_calls = 100 if offline else 75 if read_only else 150
    max_mutations = 0 if offline or read_only else 6
    save(LEASE, {
        "taskId": RUN_ID + "-" + objective,
        "ownerRole": "lead",
        "objective": objective,
        "allowedMutations": [] if offline else allowed_mutations if allowed_mutations is not None else [
            "create tagged resource group", "deploy isolated template",
            "bounded guest experiment including exact fault restore",
            "add user-approved NAT-client-only allow rule to the task gateway NSG",
            "delete verified task resource group"
        ],
        "forbiddenWork": ["other resources", "unbounded retries", "bulk evidence expansion"],
        "rollback": "restore exact owned guest faults; delete only verified task resources",
        "startedAtUtc": timestamp.isoformat(),
        "expiresAtUtc": (timestamp + dt.timedelta(minutes=duration)).isoformat(),
        "maxToolCalls": max_calls,
        "maxMutations": max_mutations, "toolCallsUsed": 0, "mutationsUsed": 0,
        "commandTimeoutSeconds": 600 if offline or read_only else 1200,
        "restoreTimeoutMinutes": 15,
        "lastCheckpointUtc": timestamp.isoformat(), "state": "active",
    })
    print(f"LIVE {RUN_ID}-{objective} | start | 0/{duration} min | "
          f"calls 0/{max_calls} | mutations 0/{max_mutations} | "
          "state running | next bounded approved operation", flush=True)


def guard(new_work=True):
    lease = json.loads(LEASE.read_text())
    expiry = dt.datetime.fromisoformat(lease["expiresAtUtc"])
    started = dt.datetime.fromisoformat(lease["startedAtUtc"])
    allowed = ("active",) if new_work else ("active", "blocked")
    if (RUNTIME / "STOP").exists() or lease["state"] not in allowed or now() >= expiry:
        raise RuntimeError("Lease stopped, blocked, or expired")
    if new_work and (
        now() - started >= (expiry - started) * 0.8
        or lease["toolCallsUsed"] >= lease["maxToolCalls"] * 0.8
        or (lease["maxMutations"] > 0
            and lease["mutationsUsed"] >= lease["maxMutations"] * 0.8)
    ):
        raise RuntimeError("80% budget reached: closure only")
    inventory = RUNTIME / "inventory.json"
    if inventory.exists():
        lifetime = json.loads(inventory.read_text())
        created = dt.datetime.fromisoformat(lifetime["createdAtUtc"])
        if now() >= created + dt.timedelta(hours=lifetime["resourceLifetimeHours"]):
            raise RuntimeError("Approved resource lifetime expired")
        if new_work and now() >= created + dt.timedelta(
            hours=lifetime.get("experimentWindowHours", 4)
        ):
            raise RuntimeError("Experiment window closed: cleanup only")
    return lease


def cli():
    executable = pathlib.Path(shutil.which("az"))
    # Avoid cmd.exe reinterpreting JSON, keys, or query punctuation on Windows.
    python = executable.parent.parent / "python.exe"
    if executable.suffix.lower() in (".cmd", ".bat") and python.exists():
        return [str(python), "-IBm", "azure.cli"]
    return [str(executable)]


def az(args, label, mutation=False, timeout=600, closure=False):
    if not SUBSCRIPTION:
        raise RuntimeError("Set AZURE_SUBSCRIPTION_ID before initial preflight")
    lease = guard(not closure)
    if mutation:
        if lease["mutationsUsed"] >= lease["maxMutations"]:
            raise RuntimeError("Mutation budget exhausted or read-only lease")
        lease["mutationsUsed"] += 1
    lease["toolCallsUsed"] += 1
    lease["lastCheckpointUtc"] = now().isoformat()
    save(LEASE, lease)
    remaining = (dt.datetime.fromisoformat(lease["expiresAtUtc"]) - now()).total_seconds()
    timeout = min(timeout, lease["commandTimeoutSeconds"], remaining)
    command = cli() + args + [
        "--subscription", SUBSCRIPTION, "--only-show-errors", "-o", "json"
    ]
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"}
    )
    save(RUNTIME / "child-process.json", {"pid": process.pid, "state": "running", "label": label})
    deadline = time.monotonic() + timeout
    try:
        while True:
            guard(False)
            seconds = deadline - time.monotonic()
            if seconds <= 0:
                raise subprocess.TimeoutExpired(command, timeout)
            try:
                out, err = process.communicate(timeout=min(seconds, 10))
                break
            except subprocess.TimeoutExpired:
                continue
    except (subprocess.TimeoutExpired, RuntimeError):
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                       capture_output=True, timeout=30, check=False)
        process.communicate(timeout=30)
        lease["state"] = "blocked"
        lease["failure"] = f"{label}: stopped or timed out"
        save(LEASE, lease)
        raise
    finally:
        save(RUNTIME / "child-process.json", {"pid": process.pid, "state": "terminated", "label": label})
    (RUNTIME / f"{label}.stdout.json").write_bytes(out)
    (RUNTIME / f"{label}.stderr.txt").write_bytes(err)
    print(f"{label}: exit={process.returncode}", flush=True)
    if process.returncode:
        print(err.decode(errors="replace"), file=sys.stderr)
        lease["state"] = "blocked"
        lease["failure"] = f"{label}: CLI exit {process.returncode}"
        save(LEASE, lease)
        raise RuntimeError(lease["failure"])
    guard(False)
    return json.loads(out or b"null")


def preflight():
    start("deployment")
    if az(["group", "exists", "-n", RG], "group-absence"):
        raise RuntimeError("Resource group exists; refusing to reuse it")
    az(["group", "create", "-n", RG, "-l", "swedencentral",
        "--tags", *[f"{k}={v}" for k, v in TAGS.items()]], "group-create", mutation=True)
    save(RUNTIME / "inventory.json", {
        "group": RG, "subscription": SUBSCRIPTION, "tags": TAGS,
        "createdAtUtc": now().isoformat(), "resourceLifetimeHours": 6,
        "retailBudgetUsd": 5,
    })
    az(["vm", "create", "-g", RG, "-n", "capacity-probe", "-l", "swedencentral",
        "--image", "Ubuntu2204", "--size", "Standard_B2ts_v2",
        "--admin-username", "azurelabuser",
        "--ssh-key-values", str(pathlib.Path.home() / ".ssh" / "id_rsa.pub"),
        "--validate"], "capacity-validation", timeout=180)
    save(RUNTIME / "capacity-passed.json", {"validatedAtUtc": now().isoformat()})


def deploy():
    guard()
    if not (RUNTIME / "capacity-passed.json").exists():
        raise RuntimeError("VM validation must precede manifest generation")
    from infra import generate
    generate()
    args = ["-g", RG, "--template-file", str(RUNTIME / "template.json"),
            "--parameters", "@" + str(RUNTIME / "parameters.json")]
    az(["deployment", "group", "validate", *args], "template-validation", timeout=180)
    result = az(["deployment", "group", "create", "--name", "appgw-tcp", *args],
                "deployment", mutation=True, timeout=1200)
    save(RUNTIME / "outputs.json", result["properties"]["outputs"])
    print(json.dumps(result["properties"]["outputs"], indent=2))


def guest(script_path, label, timeout=600, vm="backend", closure=False):
    script = pathlib.Path(script_path).resolve()
    wrapped = RUNTIME / f"{label}.sh"
    wrapped.write_text(
        "#!/bin/bash\nset -euo pipefail\ntrap 'echo LAB_EXIT=$?' EXIT\n"
        + script.read_text(), encoding="utf-8"
    )
    result = az(["vm", "run-command", "invoke", "-g", RG, "-n", vm,
                 "--command-id", "RunShellScript", "--scripts", "@" + str(wrapped)],
                label, mutation=True, timeout=timeout, closure=closure)
    messages = []
    for item in result.get("value", []):
        messages.append(item.get("message", ""))
        print(messages[-1], flush=True)
        if item.get("code", "").endswith("/failed"):
            raise RuntimeError(f"{label}: guest command failed")
    if "LAB_EXIT=0" not in "\n".join(messages):
        raise RuntimeError(f"{label}: missing guest success marker")
    return result


def install():
    source = base64.b64encode((ROOT / "experiment.py").read_bytes()).decode()
    script = RUNTIME / "install-client.sh"
    script.write_text(
        "command -v iptables\n"
        f"echo '{source}' | base64 -d > /opt/appgw-tcp/experiment.py\n"
        "python3 -m py_compile /opt/appgw-tcp/experiment.py\n"
        "echo CLIENT_INSTALLED\n"
    )
    guest(script, "install-client", timeout=180)


def recover():
    from infra import bootstrap
    source = base64.b64encode((ROOT / "experiment.py").read_bytes()).decode()
    script = RUNTIME / "bootstrap-recovery.sh"
    script.write_text(
        bootstrap() + "\n"
        + f"echo '{source}' | base64 -d > /opt/appgw-tcp/experiment.py\n"
        + "systemctl is-active appgw-tcp-a appgw-tcp-b\n"
        + "touch /var/lib/appgw-tcp/bootstrap-recovered\n"
        + "echo BOOTSTRAP_RECOVERED\n"
    )
    guest(script, "bootstrap-recovery", timeout=300)


def run_scenario(scenario):
    start(scenario)
    frontend = json.loads((RUNTIME / "outputs.json").read_text())["frontend"]["value"]
    script = RUNTIME / f"run-{scenario}.sh"
    script.write_text(
        "timeout --signal=INT --kill-after=15s 1100s python3 "
        f"/opt/appgw-tcp/experiment.py --frontend {frontend} --scenario {scenario}\n"
        "echo SCENARIO_EXIT=0\n"
    )
    guest(script, f"scenario-{scenario}", timeout=1200)


def health():
    result = az(["network", "application-gateway", "show-backend-health", "-g", RG,
                 "-n", "gateway"], "backend-health", timeout=180)
    summary = []
    for pool in result["backendAddressPools"]:
        for setting in pool["backendHttpSettingsCollection"]:
            for server in setting["servers"]:
                summary.append({"address": server["address"], "health": server["health"],
                                "setting": setting["backendHttpSettings"]["id"].split("/")[-1]})
    print(json.dumps(summary, indent=2))
    return summary


def fix_gateway_nsg():
    name = "network-gateway-nsg-swedencentral"
    nsg = az(["network", "nsg", "show", "-g", RG, "-n", name], "nsg-ownership")
    if any(nsg.get("tags", {}).get(key) != value for key, value in TAGS.items()):
        raise RuntimeError("Injected NSG is not tagged for this task")
    subnets = nsg.get("subnets", [])
    if (len(subnets) != 1
            or not subnets[0]["id"].lower().endswith("/network/subnets/gateway")
            or nsg.get("networkInterfaces")):
        raise RuntimeError("NSG is not exclusive to the task gateway subnet")
    egress = az(["network", "public-ip", "show", "-g", RG, "-n", "egress-ip"],
                "nsg-client-ip")
    az(["network", "nsg", "rule", "create", "-g", RG, "--nsg-name", name,
        "-n", "AllowTaskNatClient", "--priority", "200", "--direction", "Inbound",
        "--access", "Allow", "--protocol", "Tcp",
        "--source-address-prefixes", egress["ipAddress"] + "/32",
        "--source-port-ranges", "*", "--destination-address-prefixes", "*",
        "--destination-port-ranges", "8080", "8081", "8082",
        "--description", "Approved synthetic lab client only"],
       "nsg-task-client-rule", mutation=True, timeout=120)
    inventory = json.loads((RUNTIME / "inventory.json").read_text())
    inventory["adoptedTaskResources"] = [{
        "type": "Microsoft.Network/networkSecurityGroups", "name": name,
        "createdAtUtc": "2026-12-16T14:16:40.101177Z",
        "origin": "subscription automation; task-tagged; task subnet only; user-approved rule"
    }]
    save(RUNTIME / "inventory.json", inventory)
    ip = json.loads((RUNTIME / "outputs.json").read_text())["frontend"]["value"]
    script = RUNTIME / "nsg-restored.sh"
    script.write_text("set -eu\n" + "".join(
        "curl --noproxy '*' --fail --silent --show-error --max-time 10 "
        f"http://{ip}:{port}/ok?op=nsg-restored\n" for port in (8080, 8081, 8082)
    ))
    guest(script, "nsg-restored-traffic", timeout=180)
    health()


def expire():
    lease = json.loads(LEASE.read_text())
    child = json.loads((RUNTIME / "child-process.json").read_text())
    if now() < dt.datetime.fromisoformat(lease["expiresAtUtc"]):
        raise RuntimeError("Lease has not expired")
    if child["state"] != "terminated":
        raise RuntimeError("Previous child not confirmed terminated")
    lease.update(state="blocked", failure="Lease expired during user pause; no queued mutation executed")
    save(LEASE, lease)
    print("Expired lease preserved as blocked; no live command executed")


def collect(scenario):
    guard()
    directory = "/var/lib/appgw-tcp/" + scenario
    script = RUNTIME / f"archive-{scenario}.sh"
    script.write_text(
        "python3 - <<'PY'\n"
        "import hashlib,io,json,pathlib,tarfile\n"
        f"root=pathlib.Path('{directory}')\n"
        "names=['backend.pcap','capture.txt','client.jsonl','tcp-events.tsv',"
        "'http-requests.tsv','ledger.json','A.jsonl','B.jsonl','summary.json']\n"
        "if (root/'tcp-probes.tsv').exists(): names.append('tcp-probes.tsv')\n"
        "archive=root.with_suffix('.tar.xz')\n"
        "clients=[json.loads(line) for line in (root/'client.jsonl').read_text().splitlines()]\n"
        "operations={event['operation'] for event in clients if 'operation' in event}\n"
        "with tarfile.open(archive,'w:xz') as output:\n"
        "    for name in names:\n"
        "        if name in ('A.jsonl','B.jsonl'):\n"
        "            events=[json.loads(line) for line in (root/name).read_text().splitlines()]\n"
        "            ids={event['connection'] for event in events "
        "if event.get('operation') in operations and 'connection' in event}\n"
        "            selected=[event for event in events if event.get('connection') in ids]\n"
        "            data=(''.join(json.dumps(event)+'\\n' for event in selected)).encode()\n"
        "            info=tarfile.TarInfo(root.name+'/'+name); info.size=len(data)\n"
        "            output.addfile(info,io.BytesIO(data))\n"
        "        else:\n"
        "            output.add(root/name,arcname=root.name+'/'+name,recursive=False)\n"
        "data=archive.read_bytes()\n"
        "print('ARCHIVE_META='+json.dumps({'bytes':len(data),"
        "'sha256':hashlib.sha256(data).hexdigest()}))\n"
        "PY\n"
    )
    result = guest(script, f"archive-{scenario}", timeout=180)
    text = "\n".join(item["message"] for item in result["value"])
    line = next(line for line in text.splitlines() if line.startswith("ARCHIVE_META="))
    metadata = json.loads(line.split("=", 1)[1])
    size = metadata["bytes"]
    chunks = []
    for offset in range(0, size, 2900):
        guard()
        chunk_script = RUNTIME / "read-archive.sh"
        chunk_script.write_text(
            "python3 - <<'PY'\nimport base64,pathlib\n"
            f"data=pathlib.Path('{directory}.tar.xz').read_bytes()\n"
            f"print('CHUNK='+base64.b64encode(data[{offset}:{offset+2900}]).decode())\nPY\n"
        )
        chunk = az(["vm", "run-command", "invoke", "-g", RG, "-n", "backend",
                    "--command-id", "RunShellScript", "--scripts", "@" + str(chunk_script)],
                   f"read-{scenario}-{offset}", timeout=180)
        output = "\n".join(item["message"] for item in chunk["value"])
        value = next(line for line in output.splitlines() if line.startswith("CHUNK="))
        chunks.append(base64.b64decode(value.split("=", 1)[1], validate=True))
    data = b"".join(chunks)
    if len(data) != size or hashlib.sha256(data).hexdigest() != metadata["sha256"]:
        raise RuntimeError("Archive checksum or byte count mismatch")
    evidence = ROOT.parent / "show-output"
    evidence.mkdir(exist_ok=True)
    archive = evidence / f"{scenario}.tar.xz"
    archive.write_bytes(data)
    with tarfile.open(archive) as source:
        members = source.getmembers()
        if any(not member.isfile() or not member.name.startswith(scenario + "/")
               or ".." in pathlib.PurePosixPath(member.name).parts for member in members):
            raise RuntimeError("Unexpected archive member")
        source.extractall(evidence, filter="data")
    print(f"EVIDENCE={evidence / scenario}; checksum verified", flush=True)


def cleanup():
    if json.loads((RUNTIME / "inventory.json").read_text()).get("retainForReview"):
        raise RuntimeError("Lab retained for user review; obtain release before deletion")
    start("cleanup")
    group = az(["group", "show", "-n", RG], "cleanup-group", closure=True)
    if any(group.get("tags", {}).get(key) != value for key, value in TAGS.items()):
        raise RuntimeError("Resource group ownership tags do not match this task")
    inventory = json.loads((RUNTIME / "inventory.json").read_text())
    if inventory["group"] != RG or inventory["subscription"] != SUBSCRIPTION:
        raise RuntimeError("Runtime inventory scope mismatch")
    resources = az(["resource", "list", "-g", RG], "cleanup-inventory", closure=True)
    expected = set()
    for name in ("template.json", "public-template.json", "public-bastion-template.json"):
        path = RUNTIME / name
        if path.exists():
            template = json.loads(path.read_text())
            expected.update((item["type"].lower(), item["name"].lower())
                            for item in template["resources"])
    for vm in ("backend", "public-backend"):
        expected.add(("microsoft.compute/disks", vm + "-os"))
        expected.add(("microsoft.compute/virtualmachines/extensions", vm + "/runcommandlinux"))
    expected.update((item["type"].lower(), item["name"].lower())
                    for item in inventory.get("adoptedTaskResources", []))
    actual = {(item["type"].lower(), item["name"].lower()) for item in resources}
    if not actual.issubset(expected):
        raise RuntimeError(f"Unexpected resource in deletion inventory: {actual - expected}")
    print("Deletion preview: " + json.dumps([
        {"type": item["type"], "name": item["name"]} for item in resources
    ]), flush=True)
    save(RUNTIME / "verified-deletion-inventory.json", resources)
    az(["group", "delete", "-n", RG, "--yes"], "cleanup-delete",
       mutation=True, timeout=900, closure=True)
    exists = az(["group", "exists", "-n", RG], "cleanup-absence", closure=True)
    if exists:
        raise RuntimeError("Resource group still exists")
    lease = guard(False)
    lease["state"] = "completed"
    lease["resourceState"] = "deleted; resource group absence verified"
    save(LEASE, lease)
    print("CLEANUP_VERIFIED: task resource group absent", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=[
        "preflight", "deploy", "guest", "start", "close", "install", "run", "health",
        "collect", "recover", "cleanup", "fix-nsg", "expire"
    ])
    parser.add_argument("--script")
    parser.add_argument("--label", default="guest")
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--recovery", action="store_true")
    options = parser.parse_args()
    if options.action == "preflight":
        preflight()
    elif options.action == "deploy":
        deploy()
    elif options.action == "guest":
        guest(options.script, options.label, options.timeout)
    elif options.action == "start":
        start(options.label, recovery=options.recovery)
    elif options.action == "install":
        install()
    elif options.action == "run":
        run_scenario(options.label)
    elif options.action == "health":
        health()
    elif options.action == "collect":
        collect(options.label)
    elif options.action == "recover":
        recover()
    elif options.action == "cleanup":
        cleanup()
    elif options.action == "fix-nsg":
        fix_gateway_nsg()
    elif options.action == "expire":
        expire()
    else:
        lease = guard(False)
        lease["state"] = "blocked" if options.label == "blocked" else "completed"
        save(LEASE, lease)
        print("Lease closed")
