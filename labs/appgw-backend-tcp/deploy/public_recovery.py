"""Use authenticated SSH without weakening the subscription's private-storage policy."""
import ipaddress
import json
import pathlib
import subprocess

import control as c
from public_control import download, upload_code, close


def host_key(result):
    text = "\n".join(item.get("message", "") for item in result["value"])
    return next(line.strip() for line in text.splitlines()
                if line.startswith("ssh-ed25519 ")).split()[:2]


def main():
    c.start("public-evidence-transport-recovery", recovery=True, allowed_mutations=[
        "configure SSH 2222 on task public VM with host-key verification",
        "allow TCP 2222 from the current desktop IPv4 only on task public backend NSG",
        "install corrected archive-only helper on task VMs and verify restored traffic",
        "deploy task Log Analytics workspace and change task gateway access-log destination",
        "archive existing stopped capture without repeating or altering its packets"
    ])
    settings = json.loads((c.RUNTIME / "public-addresses.json").read_text())
    source = json.loads((c.RUNTIME / "desktop-egress.json").read_text())["ip"]
    if not isinstance(ipaddress.ip_address(source), ipaddress.IPv4Address):
        raise RuntimeError("Evidence SSH requires the recorded IPv4 source")
    key = pathlib.Path.home() / ".ssh" / "id_rsa"
    probe = subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", str(key)],
                           capture_output=True, timeout=10)
    extra = ""
    if probe.returncode:
        key = c.RUNTIME / "evidence-ed25519"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                       capture_output=True, timeout=10, check=True)
        public = key.with_suffix(".pub").read_text().strip()
        extra = (
            "install -d -o azurelabuser -g azurelabuser -m 0700 /home/azurelabuser/.ssh\n"
            f"echo '{public}' >> /home/azurelabuser/.ssh/authorized_keys\n"
            "chown azurelabuser:azurelabuser /home/azurelabuser/.ssh/authorized_keys\n"
            "chmod 0600 /home/azurelabuser/.ssh/authorized_keys\n"
        )
    target = upload_code("public-backend", "public-ssh-recovery",
                         extra
                         + "printf 'Port 2222\\n' > /etc/ssh/sshd_config.d/60-appgw-evidence.conf\n"
                         + "/usr/sbin/sshd -t\nsystemctl reload ssh\n"
                         + "cat /etc/ssh/ssh_host_ed25519_key.pub\n")
    client = upload_code("backend", "private-ssh-recovery",
                         extra + "cat /etc/ssh/ssh_host_ed25519_key.pub\n"
                         + "ulimit -n 65536\n"
                         + "python3 /opt/appgw-tcp/public_client.py --frontend "
                         + settings["frontend"]
                         + " --scenario readiness --run public-recovery-readiness\n")
    c.az(["network", "nsg", "rule", "create", "-g", c.RG,
          "--nsg-name", "public-backend-nsg", "-n", "DesktopEvidenceSsh",
          "--priority", "120", "--direction", "Inbound", "--access", "Allow",
          "--protocol", "Tcp", "--source-address-prefixes", source + "/32",
          "--source-port-ranges", "*", "--destination-address-prefixes", "10.216.2.4/32",
          "--destination-port-ranges", "2222", "--description",
          "Authenticated temporary evidence access from one desktop"],
         "public-ssh-source-rule", mutation=True, timeout=180)
    known = c.RUNTIME / "evidence-known-hosts"
    known.write_text(
        "appgw-public " + " ".join(host_key(target)) + "\n"
        + "appgw-private " + " ".join(host_key(client)) + "\n"
    )
    quoted_key = str(key).replace("\\", "\\\\")
    quoted_known = str(known).replace("\\", "\\\\")
    config = ""
    for alias, address, port in (
        ("appgw-public", settings["publicA"], 2222),
        ("appgw-private", "10.216.1.4", 22)
    ):
        config += (
            f"Host {alias}\n  HostName {address}\n  Port {port}\n"
            f"  HostKeyAlias {alias}\n  User azurelabuser\n"
            f'  IdentityFile "{quoted_key}"\n  UserKnownHostsFile "{quoted_known}"\n'
            "  IdentitiesOnly yes\n  BatchMode yes\n  StrictHostKeyChecking yes\n"
            "  ConnectTimeout 15\n  ServerAliveInterval 15\n  ServerAliveCountMax 2\n"
        )
        if alias == "appgw-private":
            config += "  ProxyJump appgw-public\n"
    (c.RUNTIME / "evidence-ssh.conf").write_text(config)
    for alias in ("appgw-public", "appgw-private"):
        subprocess.run(["ssh", "-F", str(c.RUNTIME / "evidence-ssh.conf"), alias, "true"],
                       capture_output=True, timeout=45, check=True)
    workspace = "appgw-snat-observations"
    workspace_id = f"[resourceId('Microsoft.OperationalInsights/workspaces','{workspace}')]"
    template = {
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
        "contentVersion": "1.0.0.0",
        "resources": [
            {"type": "Microsoft.OperationalInsights/workspaces", "apiVersion": "2022-10-01",
             "name": workspace, "location": "swedencentral", "tags": c.TAGS,
             "properties": {"sku": {"name": "PerGB2018"}, "retentionInDays": 30,
                            "workspaceCapping": {"dailyQuotaGb": 1},
                            "publicNetworkAccessForIngestion": "Enabled",
                            "publicNetworkAccessForQuery": "Enabled"}},
            {"type": "Microsoft.Insights/diagnosticSettings", "apiVersion": "2021-05-01-preview",
             "name": "public-snat-access",
             "scope": "[resourceId('Microsoft.Network/applicationGateways','gateway')]",
             "dependsOn": [workspace_id], "properties": {
                 "workspaceId": workspace_id, "storageAccountId": None,
                 "logAnalyticsDestinationType": "Dedicated",
                 "logs": [{"category": "ApplicationGatewayAccessLog", "enabled": True}]
             }}
        ]
    }
    path = c.RUNTIME / "public-observations-template.json"
    c.save(path, template)
    c.az(["deployment", "group", "create", "-g", c.RG, "-n", "public-snat-observations",
          "--template-file", str(path)], "public-observations-deployment",
         mutation=True, timeout=300)
    c.az(["monitor", "log-analytics", "workspace", "show", "-g", c.RG, "-n", workspace],
         "public-observations-workspace", closure=True)
    upload_code("public-backend", "public-compare-archive-recovery",
                "python3 /opt/appgw-tcp/public_guest.py finish --run public-compare-target\n")
    download("public-compare-target")
    download("public-compare-client")
    close("PASS restored comparison evidence recovered over authenticated SSH; storage policy unchanged")


if __name__ == "__main__":
    main()
