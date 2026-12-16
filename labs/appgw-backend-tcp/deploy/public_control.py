"""Bounded public/private extension operations and authenticated evidence transfer."""
import argparse
import base64
import contextlib
import datetime as dt
import hashlib
import json
import os
import pathlib
import socket
import subprocess
import tarfile
import time

import control as c
from public_infra import ACCOUNT, CONTAINER, gateway_body, generate

GATEWAY = (
    f"https://management.azure.com/subscriptions/{c.SUBSCRIPTION}/resourceGroups/"
    f"{c.RG}/providers/Microsoft.Network/applicationGateways/gateway?api-version=2025-01-01"
)


def close(result):
    lease = c.guard(False)
    lease.update(state="completed", result=result)
    c.save(c.LEASE, lease)
    print(result, flush=True)


def checkpoint(phase):
    lease = c.guard(False)
    elapsed = (c.now() - dt.datetime.fromisoformat(lease["startedAtUtc"])).total_seconds() / 60
    print(f"LIVE {lease['taskId']} | {phase} | {elapsed:.1f}/60 min | "
          f"calls {lease['toolCallsUsed']}/150 | mutations {lease['mutationsUsed']}/6 | "
          "state running | next bounded gateway readiness check", flush=True)


def wait_gateway(label, minutes=25):
    deadline = time.monotonic() + minutes * 60
    while True:
        raw = c.az(["rest", "--method", "get", "--url", GATEWAY],
                   label + "-state", timeout=90, closure=True)
        state = raw["properties"]["provisioningState"]
        print(f"GATEWAY_STATE={state}", flush=True)
        if state == "Succeeded":
            return raw
        if state == "Failed" or time.monotonic() >= deadline:
            raise RuntimeError(f"Gateway configuration not ready: {state}")
        checkpoint("gateway provisioning")
        time.sleep(30)


def deploy():
    c.start("public-snat-infrastructure")
    check = c.az(["storage", "account", "check-name", "-n", ACCOUNT],
                 "public-account-name")
    if not check["nameAvailable"]:
        raise RuntimeError("New evidence account name unavailable; refusing to reuse")
    identity = c.az(["vm", "identity", "assign", "-g", c.RG, "-n", "backend"],
                    "public-client-identity", mutation=True, timeout=180)
    principal = identity["systemAssignedIdentity"]
    if isinstance(principal, dict):
        principal = principal["principalId"]
    frontend = json.loads((c.RUNTIME / "outputs.json").read_text())["frontend"]["value"]
    generate(principal, frontend)
    args = ["-g", c.RG, "--template-file", str(c.RUNTIME / "public-template.json"),
            "--parameters", "@" + str(c.RUNTIME / "public-parameters.json")]
    c.az(["deployment", "group", "validate", *args], "public-template-validation",
         timeout=180)
    c.az(["deployment", "group", "create", "-n", "public-snat-targets", *args],
         "public-target-deployment", mutation=True, timeout=900)
    addresses = []
    for name in ("public-a-ip", "public-b-ip"):
        value = c.az(["network", "public-ip", "show", "-g", c.RG, "-n", name],
                     name)
        addresses.append(value["ipAddress"])
    c.save(c.RUNTIME / "public-addresses.json", {
        "frontend": frontend, "publicA": addresses[0], "publicB": addresses[1],
        "storageAccount": ACCOUNT, "container": CONTAINER
    })
    raw = c.az(["rest", "--method", "get", "--url", GATEWAY],
               "gateway-public-preserved-baseline")
    c.save(c.RUNTIME / "gateway-public-body.json",
           gateway_body(raw, *addresses, capacity=2))
    c.az(["rest", "--method", "put", "--url", GATEWAY,
          "--body", "@" + str(c.RUNTIME / "gateway-public-body.json")],
         "gateway-public-put", mutation=True, timeout=180)
    egress = c.az(["network", "public-ip", "show", "-g", c.RG, "-n", "egress-ip"],
                  "public-client-egress")
    c.az(["network", "nsg", "rule", "create", "-g", c.RG,
          "--nsg-name", "network-gateway-nsg-swedencentral", "-n", "AllowTaskNatClient",
          "--priority", "200", "--direction", "Inbound", "--access", "Allow",
          "--protocol", "Tcp", "--source-address-prefixes", egress["ipAddress"] + "/32",
          "--source-port-ranges", "*", "--destination-address-prefixes", "*",
          "--destination-port-ranges", *map(str, (8080, 8081, 8082, 8090, 8091, 8092,
                                               8093, 8094, 8095)),
          "--description", "Authorized synthetic lab client only"],
         "public-frontend-client-rule", mutation=True, timeout=180)
    wait_gateway("public-gateway")
    resources = c.az(["resource", "list", "-g", c.RG], "public-created-inventory",
                     closure=True)
    inventory = json.loads((c.RUNTIME / "inventory.json").read_text())
    inventory["extensionResourceInventory"] = [
        {"type": item["type"], "name": item["name"], "id": item["id"]}
        for item in resources
    ]
    c.save(c.RUNTIME / "inventory.json", inventory)
    close("PASS public target infrastructure ready; private listeners preserved; no faults")


def upload_code(vm, label, commands="", timeout=300):
    files = ("public_guest.py", "public_client.py")
    script = ""
    for name in files:
        data = base64.b64encode((c.ROOT / name).read_bytes()).decode()
        script += f"echo '{data}' | base64 -d > /opt/appgw-tcp/{name}\n"
    script += "python3 -m py_compile /opt/appgw-tcp/public_guest.py /opt/appgw-tcp/public_client.py\n"
    script += commands
    path = c.RUNTIME / (label + ".sh")
    path.write_text(script)
    return c.guest(path, label, timeout=timeout, vm=vm)


def readiness():
    c.start("public-snat-readiness")
    upload_code("public-backend", "public-target-ready",
                "cloud-init status --wait\n"
                "systemctl is-active appgw-tcp-public-a appgw-tcp-public-alt appgw-tcp-public-b\n"
                "ip -o -4 addr show\n"
                "ss -lnt '( sport = :8080 or sport = :8081 or sport = :9080 or sport = :9081 )'\n")
    addresses = json.loads((c.RUNTIME / "public-addresses.json").read_text())
    frontend = addresses["frontend"]
    upload_code("backend", "public-client-ready",
                "ulimit -n 65536\n"
                "python3 /opt/appgw-tcp/public_client.py --frontend " + frontend
                + " --scenario readiness\n")
    health = c.health()
    if not health or any(server["health"] != "Healthy" for server in health):
        raise RuntimeError("Infrastructure listener readiness left unhealthy targets")
    close("PASS public/private listener readiness; no fault or load processes")


def run_guest(vm, action, label, extra="", timeout=1000, closure=False):
    path = c.RUNTIME / (label + ".sh")
    path.write_text(
        "ulimit -n 65536\n"
        f"timeout --signal=INT --kill-after=10s {timeout - 30}s python3 "
        f"/opt/appgw-tcp/{action} {extra}\n"
    )
    return c.guest(path, label, timeout=timeout, vm=vm, closure=closure)


def compare():
    c.start("public-private-tcp-compare")
    addresses = json.loads((c.RUNTIME / "public-addresses.json").read_text())
    name = "public-compare-target"
    started = False
    try:
        upload_code("public-backend", "public-compare-capture",
                    f"python3 /opt/appgw-tcp/public_guest.py start --run {name}\n")
        started = True
        run_guest("backend", "public_client.py", "public-compare-client",
                  f"--frontend {addresses['frontend']} --scenario compare --run public-compare",
                  timeout=300)
        run_guest("public-backend", "public_guest.py", "public-compare-syn-fault",
                  f"fault --run {name}", timeout=180)
        path = c.RUNTIME / "public-compare-syn.sh"
        path.write_text(
            "ulimit -n 65536\n"
            "timeout --signal=INT --kill-after=10s 150s python3 /opt/appgw-tcp/public_client.py "
            f"--frontend {addresses['frontend']} --scenario syn --run public-compare-syn\n"
            "python3 /opt/appgw-tcp/public_guest.py upload --run public-compare-client "
            "--directories public-compare public-compare-syn\n"
        )
        c.guest(path, "public-compare-syn-client", timeout=400)
    finally:
        if started:
            run_guest("public-backend", "public_guest.py", "public-compare-restore",
                      f"finish --run {name}", timeout=300, closure=True)
    health = c.az(["network", "application-gateway", "show-backend-health", "-g", c.RG,
                   "-n", "gateway"], "public-compare-restored-health", closure=True)
    servers = [server for pool in health["backendAddressPools"]
               for setting in pool["backendHttpSettingsCollection"]
               for server in setting["servers"]]
    if any(server["health"] != "Healthy" for server in servers):
        raise RuntimeError("Public comparison restore health failed")
    download("public-compare-target")
    download("public-compare-client")
    close("PASS public/private comparison complete; SYN faults absent, capture stopped, all targets Healthy")


def pressure(name, port, ceiling, release=None):
    c.start(name)
    addresses = json.loads((c.RUNTIME / "public-addresses.json").read_text())
    raw = c.az(["rest", "--method", "get", "--url", GATEWAY], name + "-gateway")
    if raw["properties"]["provisioningState"] != "Succeeded":
        raise RuntimeError("Gateway is not at a stable pressure baseline")
    capture = name + "-target"
    started = False
    try:
        upload_code("public-backend", name + "-capture",
                    f"python3 /opt/appgw-tcp/public_guest.py start --run {capture} --control-only\n")
        started = True
        upload_code("backend", name + "-load",
                    "ulimit -n 65536\n"
                    "timeout --signal=INT --kill-after=10s 850s python3 "
                    f"/opt/appgw-tcp/public_client.py --frontend {addresses['frontend']} "
                    f"--run {name} --scenario pressure --port {port} --ceiling {ceiling} "
                    + (f"--release {release}" if release else "") + "\n"
                    f"python3 /opt/appgw-tcp/public_guest.py upload --run {name}-client "
                    f"--directories {name}\n", timeout=1000)
    finally:
        if started:
            run_guest("public-backend", "public_guest.py", name + "-restore",
                      f"finish --run {capture}", timeout=300, closure=True)
    health = c.az(["network", "application-gateway", "show-backend-health", "-g", c.RG,
                   "-n", "gateway"], name + "-restored-health", closure=True)
    servers = [server for pool in health["backendAddressPools"]
               for setting in pool["backendHttpSettingsCollection"]
               for server in setting["servers"]]
    if not servers or any(server["health"] != "Healthy" for server in servers):
        raise RuntimeError("Pressure restore did not leave every target healthy")
    download(capture)
    download(name + "-client")
    close(f"PASS bounded pressure capture complete: {name}; exact maximum not inferred")


def scale(capacity):
    c.start(f"public-snat-scale-{capacity}")
    raw = c.az(["rest", "--method", "get", "--url", GATEWAY],
               f"public-scale-{capacity}-before")
    body = {key: raw[key] for key in ("location", "tags", "properties")}
    body["properties"]["sku"]["capacity"] = capacity
    path = c.RUNTIME / f"public-scale-{capacity}-body.json"
    c.save(path, body)
    c.az(["rest", "--method", "put", "--url", GATEWAY, "--body", "@" + str(path)],
         f"public-scale-{capacity}-put", mutation=True, timeout=180)
    result = wait_gateway(f"public-scale-{capacity}")
    if result["properties"]["sku"]["capacity"] != capacity:
        raise RuntimeError("Configured scale was not applied")
    health = c.health()
    if not health or any(server["health"] != "Healthy" for server in health):
        raise RuntimeError("Scale change left unhealthy backend targets")
    close(f"PASS configured capacity {capacity}; access-log instances still require verification")


def syn_recycle(name):
    c.start(name, allowed_mutations=[
        "capture only new task public-backend TCP control packets",
        "drop only task gateway public SYNs to alternate application port for at most 600 seconds",
        "run one 3072-connection SYN saturation cohort and eight 64-connection recycling probes",
        "remove exact fault and stop owned capture/monitor; verify healthy baseline"
    ])
    settings = json.loads((c.RUNTIME / "public-addresses.json").read_text())
    capture = name + "-target"
    started = False
    try:
        upload_code("public-backend", name + "-capture",
                    f"python3 /opt/appgw-tcp/public_guest.py start --run {capture} --control-only\n")
        started = True
        run_guest("public-backend", "public_guest.py", name + "-fault",
                  f"fault --run {capture} --port 8081 --source {settings['frontend']}/32 "
                  "--fault-seconds 600", timeout=180)
        upload_code("backend", name + "-load",
                    "ulimit -n 65536\n"
                    "timeout --signal=INT --kill-after=10s 430s python3 "
                    f"/opt/appgw-tcp/public_client.py --frontend {settings['frontend']} "
                    f"--run {name} --scenario syn-recycle\n"
                    f"python3 /opt/appgw-tcp/public_guest.py upload --run {name}-client "
                    f"--directories {name}\n", timeout=600)
    finally:
        if started:
            run_guest("public-backend", "public_guest.py", name + "-restore",
                      f"finish --run {capture}", timeout=300, closure=True)
    health = c.az(["network", "application-gateway", "show-backend-health", "-g", c.RG,
                   "-n", "gateway"], name + "-restored-health", closure=True)
    if any(server["health"] != "Healthy" for pool in health["backendAddressPools"]
           for setting in pool["backendHttpSettingsCollection"] for server in setting["servers"]):
        raise RuntimeError("SYN recycle restore did not leave every target healthy")
    download(capture)
    download(name + "-client")
    close("PASS bounded SYN-timeout cohorts captured; exact release timer requires tuple analysis")

def idle_timeout(name):
    c.start(name, allowed_mutations=[
        "temporarily change only public-dedicated HTTP request timeout from 20 to 40 seconds",
        "capture four matched public/private default/dedicated idle connections",
        "restore public-dedicated timeout to 20 seconds and verify all targets healthy"
    ])
    settings = json.loads((c.RUNTIME / "public-addresses.json").read_text())
    raw = c.az(["rest", "--method", "get", "--url", GATEWAY], name + "-before")
    if raw["properties"]["provisioningState"] != "Succeeded":
        raise RuntimeError("Idle timeout experiment requires stable gateway configuration")
    body = {key: raw[key] for key in ("location", "tags", "properties")}
    target = next(item for item in body["properties"]["backendHttpSettingsCollection"]
                  if item["name"] == "public-dedicated")
    if target["properties"]["requestTimeout"] != 20:
        raise RuntimeError("Unexpected baseline HTTP timeout")
    original = json.dumps(body)
    target["properties"]["requestTimeout"] = 40
    path = c.RUNTIME / (name + "-body.json")
    c.save(path, body)
    changed = False
    started = False
    capture = name + "-target"
    try:
        changed = True
        c.az(["rest", "--method", "put", "--url", GATEWAY, "--body", "@" + str(path)],
             name + "-timeout40", mutation=True, timeout=180)
        wait_gateway(name + "-timeout40")
        upload_code("public-backend", name + "-capture",
                    f"python3 /opt/appgw-tcp/public_guest.py start --run {capture}\n")
        started = True
        upload_code("backend", name + "-load",
                    f"python3 /opt/appgw-tcp/public_client.py --frontend {settings['frontend']} "
                    f"--run {name} --scenario idle\n"
                    f"python3 /opt/appgw-tcp/public_guest.py upload --run {name}-client "
                    f"--directories {name}\n", timeout=240)
    finally:
        try:
            if started:
                run_guest("public-backend", "public_guest.py", name + "-capture-stop",
                          f"finish --run {capture}", timeout=300, closure=True)
        finally:
            if changed:
                c.save(path, json.loads(original))
                c.az(["rest", "--method", "put", "--url", GATEWAY,
                      "--body", "@" + str(path)], name + "-timeout20-restore",
                     mutation=True, timeout=180, closure=True)
                wait_gateway(name + "-restored")
    health = c.az(["network", "application-gateway", "show-backend-health", "-g", c.RG,
                   "-n", "gateway"], name + "-restored-health", closure=True)
    if any(server["health"] != "Healthy" for pool in health["backendAddressPools"]
           for setting in pool["backendHttpSettingsCollection"] for server in setting["servers"]):
        raise RuntimeError("Idle timeout restore health failed")
    download(capture)
    download(name + "-client")
    close("PASS idle timeout intervention captured; original timeout 20 restored; all targets Healthy")


def download(name):
    c.guard(False)
    alias = "appgw-private" if name.endswith("-client") else "appgw-public"
    config = str(c.RUNTIME / "evidence-ssh.conf")
    remote = f"/var/lib/appgw-tcp/{name}.tar.xz"
    directory = c.ROOT.parent / "show-output"
    archive = directory / (name + ".tar.xz")
    with bastion_tunnel():
        checked = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=30", "-F", config, alias, "sha256sum " + remote],
            capture_output=True, text=True, timeout=90
        )
        (c.RUNTIME / (name + "-ssh-check.stderr.txt")).write_text(checked.stderr)
        if checked.returncode:
            raise RuntimeError(f"Pinned SSH checksum failed ({checked.returncode}); see private SSH diagnostic")
        checksum = checked.stdout.split()[0]
        copied = subprocess.run(
            ["scp", "-q", "-o", "ConnectTimeout=30", "-F", config, alias + ":" + remote, str(archive)],
            capture_output=True, text=True, timeout=180
        )
        (c.RUNTIME / (name + "-scp.stderr.txt")).write_text(copied.stderr)
        if copied.returncode:
            raise RuntimeError(f"Pinned SCP transfer failed ({copied.returncode}); see private SCP diagnostic")
    if hashlib.sha256(archive.read_bytes()).hexdigest() != checksum:
        raise RuntimeError("SSH evidence checksum mismatch")
    metadata = {"name": name, "bytes": archive.stat().st_size,
                "sha256": checksum, "transport": "host-key-pinned SSH"}
    c.save(directory / (name + ".meta.json"), metadata)
    with tarfile.open(archive) as source:
        members = source.getmembers()
        if len(members) > 200 or any(
            not (member.isfile() or member.isdir())
            or member.name.startswith(("/", "\\"))
            or ".." in pathlib.PurePosixPath(member.name).parts
            for member in members
        ):
            raise RuntimeError("Unexpected public evidence archive member")
        source.extractall(directory, filter="data")
    print(json.dumps(metadata), flush=True)


@contextlib.contextmanager
def bastion_tunnel():
    c.guard(False)
    target = (f"/subscriptions/{c.SUBSCRIPTION}/resourceGroups/{c.RG}/providers/"
              "Microsoft.Compute/virtualMachines/public-backend")
    with (c.RUNTIME / "bastion-tunnel.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(c.cli() + [
            "network", "bastion", "tunnel", "-g", c.RG, "-n", "evidence-bastion",
            "--target-resource-id", target, "--resource-port", "2222", "--port", "50222",
            "--subscription", c.SUBSCRIPTION, "--only-show-errors"
        ], stdout=log, stderr=log)
        c.save(c.RUNTIME / "bastion-tunnel-process.json",
               {"pid": process.pid, "state": "running"})
        try:
            deadline = time.monotonic() + 90
            while True:
                c.guard(False)
                if process.poll() is not None:
                    raise RuntimeError("Bastion tunnel exited; inspect private transport log")
                try:
                    with socket.create_connection(("127.0.0.1", 50222), timeout=1):
                        break
                except (ConnectionRefusedError, socket.timeout):
                    if time.monotonic() >= deadline:
                        raise RuntimeError("Bastion local tunnel readiness deadline exceeded")
                    time.sleep(2)
            yield
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
            c.save(c.RUNTIME / "bastion-tunnel-process.json",
                   {"pid": process.pid, "state": "terminated"})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("deploy", "readiness", "compare", "pressure", "syn-recycle", "idle-timeout",
                                          "scale", "download"))
    parser.add_argument("--name")
    parser.add_argument("--port", type=int, default=8091)
    parser.add_argument("--ceiling", type=int, default=8192)
    parser.add_argument("--release", choices=("fin", "rst", "frontend-fin"))
    parser.add_argument("--capacity", type=int, choices=(2, 4))
    args = parser.parse_args()
    if args.action == "deploy":
        deploy()
    elif args.action == "readiness":
        readiness()
    elif args.action == "compare":
        compare()
    elif args.action == "pressure":
        pressure(args.name, args.port, args.ceiling, args.release)
    elif args.action == "scale":
        scale(args.capacity)
    elif args.action == "syn-recycle":
        syn_recycle(args.name)
    elif args.action == "idle-timeout":
        idle_timeout(args.name)
    else:
        download(args.name)
