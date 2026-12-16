"""HTTPS Bastion evidence transport; no Internet SSH or storage-policy changes."""
import json

import control as c
from infra import resource, rid
from public_control import close, download, upload_code


def main():
    c.start("public-evidence-bastion-recovery", recovery=True, allowed_mutations=[
        "deploy task Standard Bastion, its Standard public IP and dedicated /26 subnet",
        "deploy task Log Analytics workspace and change task gateway access-log sink",
        "archive existing stopped capture without repeating or modifying the experiment"
    ])
    subnet = resource("virtualNetworks/subnets", "network/AzureBastionSubnet",
                      {"addressPrefix": "10.216.3.0/26"})
    subnet.pop("tags")
    subnet.pop("location")
    subnet_id = "[resourceId('Microsoft.Network/virtualNetworks/subnets','network','AzureBastionSubnet')]"
    workspace_id = "[resourceId('Microsoft.OperationalInsights/workspaces','appgw-snat-observations')]"
    resources = [
        subnet,
        resource("publicIPAddresses", "evidence-bastion-ip", {
            "publicIPAllocationMethod": "Static", "publicIPAddressVersion": "IPv4"
        }, sku={"name": "Standard"}),
        resource("bastionHosts", "evidence-bastion", {
            "enableTunneling": True, "scaleUnits": 2, "ipConfigurations": [{
                "name": "bastion", "properties": {
                    "subnet": {"id": subnet_id},
                    "publicIPAddress": {"id": rid("publicIPAddresses", "evidence-bastion-ip")}
                }
            }]
        }, [subnet_id, rid("publicIPAddresses", "evidence-bastion-ip")],
                 sku={"name": "Standard"}),
        {"type": "Microsoft.OperationalInsights/workspaces", "apiVersion": "2022-10-01",
         "name": "appgw-snat-observations", "location": "swedencentral", "tags": c.TAGS,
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
    path = c.RUNTIME / "public-bastion-template.json"
    c.save(path, {
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
        "contentVersion": "1.0.0.0", "resources": resources
    })
    c.az(["deployment", "group", "validate", "-g", c.RG, "--template-file", str(path)],
         "public-bastion-validation", timeout=180)
    c.az(["deployment", "group", "create", "-g", c.RG, "-n", "public-evidence-bastion",
          "--template-file", str(path)], "public-bastion-deployment",
         mutation=True, timeout=1200)
    c.az(["monitor", "log-analytics", "workspace", "show", "-g", c.RG,
          "-n", "appgw-snat-observations"], "public-observations-workspace")
    config = c.RUNTIME / "evidence-ssh.conf"
    addresses = json.loads((c.RUNTIME / "public-addresses.json").read_text())
    text = config.read_text().replace("HostName " + addresses["publicA"], "HostName 127.0.0.1")
    config.write_text(text.replace("Port 2222", "Port 50222"))
    upload_code("public-backend", "public-compare-bastion-archive",
                "python3 /opt/appgw-tcp/public_guest.py finish --run public-compare-target\n")
    download("public-compare-target")
    download("public-compare-client")
    close("PASS comparison evidence recovered; Bastion HTTPS transport; storage policy preserved")


if __name__ == "__main__":
    main()
