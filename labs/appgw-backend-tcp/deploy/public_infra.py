"""Additional isolated public targets; the original private topology is preserved."""
import base64
import json
import pathlib

from control import ROOT, RUNTIME, TAGS, save
from infra import resource, rid

ACCOUNT = "appgwtcp5b9d7d23"
CONTAINER = "evidence"


def bootstrap():
    source = base64.b64encode((ROOT / "backend.py").read_bytes()).decode()
    script = f"""#!/bin/bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq tcpdump tshark python3 iptables
install -d -m 0755 /opt/appgw-tcp /var/lib/appgw-tcp
echo '{source}' | base64 -d > /opt/appgw-tcp/backend.py
IFACE=$(ip -o route show default | awk '{{print $5; exit}}')
if ! ip -o -4 address show dev "$IFACE" | awk '{{print $4}}' | grep -Fxq '10.216.2.5/24'; then
    ip address add 10.216.2.5/24 dev "$IFACE"
fi
"""
    for name, address, app, health, control in (
        ("public-a", "10.216.2.4", 8080, 9080, 9090),
        ("public-alt", "10.216.2.4", 8081, 9081, 9091),
        ("public-b", "10.216.2.5", 8080, 9080, 9092),
    ):
        script += f"""cat > /etc/systemd/system/appgw-tcp-{name}.service <<'UNIT'
[Unit]
After=network-online.target
[Service]
ExecStart=/usr/bin/python3 /opt/appgw-tcp/backend.py --address {address} --name {name} --app-port {app} --health-port {health} --control-port {control}
Restart=no
LimitNOFILE=65536
RuntimeMaxSec=43200
[Install]
WantedBy=multi-user.target
UNIT
"""
    return script + (
        "systemctl daemon-reload\n"
        "systemctl enable --now appgw-tcp-public-a appgw-tcp-public-alt appgw-tcp-public-b\n"
        "touch /var/lib/appgw-tcp/public-bootstrap-ready\n"
    )


def generate(client_principal, gateway_ip):
    if not (RUNTIME / "public-capacity-passed.json").exists():
        raise RuntimeError("Public VM catalog and live validation must precede manifest")
    resources = []
    for name in ("public-a-ip", "public-b-ip"):
        resources.append(resource("publicIPAddresses", name, {
            "publicIPAllocationMethod": "Static", "publicIPAddressVersion": "IPv4"
        }, sku={"name": "Standard"}))
    rules = []
    for index, (name, source) in enumerate((
        ("GatewayPublic", gateway_ip + "/32"),
        ("GatewayPrivate", "10.216.0.0/24"),
        ("TaskClientPrivate", "10.216.1.0/24"),
    )):
        rules.append({"name": name, "properties": {
            "priority": 100 + index, "direction": "Inbound", "access": "Allow",
            "protocol": "Tcp", "sourceAddressPrefix": source, "sourcePortRange": "*",
            "destinationAddressPrefix": "*",
            "destinationPortRanges": ["8080", "8081", "9080", "9081"]
        }})
    resources.append(resource("networkSecurityGroups", "public-backend-nsg",
                              {"securityRules": rules}))
    subnet = resource("virtualNetworks/subnets", "network/public-backend", {
        "addressPrefix": "10.216.2.0/24",
        "networkSecurityGroup": {"id": rid("networkSecurityGroups", "public-backend-nsg")}
    }, [rid("networkSecurityGroups", "public-backend-nsg")])
    subnet.pop("tags")
    subnet.pop("location")
    resources.append(subnet)
    subnet_id = "[resourceId('Microsoft.Network/virtualNetworks/subnets','network','public-backend')]"
    resources.append(resource("networkInterfaces", "public-backend-nic", {
        "ipConfigurations": [
            {"name": name, "properties": {
                "primary": index == 0, "privateIPAddress": address,
                "privateIPAllocationMethod": "Static", "subnet": {"id": subnet_id},
                "publicIPAddress": {"id": rid("publicIPAddresses", pip)}
            }}
            for index, (name, address, pip) in enumerate((
                ("primary", "10.216.2.4", "public-a-ip"),
                ("secondary", "10.216.2.5", "public-b-ip")
            ))
        ]
    }, [subnet_id, rid("publicIPAddresses", "public-a-ip"),
        rid("publicIPAddresses", "public-b-ip")]))
    resources.append({
        "type": "Microsoft.Storage/storageAccounts", "apiVersion": "2023-05-01",
        "name": ACCOUNT, "location": "swedencentral", "tags": TAGS,
        "kind": "StorageV2", "sku": {"name": "Standard_LRS"},
        "properties": {
            "minimumTlsVersion": "TLS1_2", "allowBlobPublicAccess": False,
            "supportsHttpsTrafficOnly": True
        }
    })
    container_id = f"[resourceId('Microsoft.Storage/storageAccounts/blobServices/containers','{ACCOUNT}','default','{CONTAINER}')]"
    resources.append({
        "type": "Microsoft.Storage/storageAccounts/blobServices/containers",
        "apiVersion": "2023-05-01", "name": f"{ACCOUNT}/default/{CONTAINER}",
        "dependsOn": [f"[resourceId('Microsoft.Storage/storageAccounts','{ACCOUNT}')]"],
        "properties": {"publicAccess": "None"}
    })
    vm_id = "[resourceId('Microsoft.Compute/virtualMachines','public-backend')]"
    resources.append({
        "type": "Microsoft.Compute/virtualMachines", "apiVersion": "2024-07-01",
        "name": "public-backend", "location": "swedencentral", "tags": TAGS,
        "identity": {"type": "SystemAssigned"},
        "dependsOn": [rid("networkInterfaces", "public-backend-nic")],
        "properties": {
            "hardwareProfile": {"vmSize": "Standard_B2ts_v2"},
            "storageProfile": {
                "imageReference": {
                    "publisher": "Canonical", "offer": "0001-com-ubuntu-server-jammy",
                    "sku": "22_04-lts-gen2", "version": "latest"
                },
                "osDisk": {"name": "public-backend-os", "createOption": "FromImage",
                           "diskSizeGB": 30,
                           "managedDisk": {"storageAccountType": "StandardSSD_LRS"}}
            },
            "osProfile": {
                "computerName": "public-backend", "adminUsername": "azurelabuser",
                "customData": base64.b64encode(bootstrap().encode()).decode(),
                "linuxConfiguration": {
                    "disablePasswordAuthentication": True,
                    "ssh": {"publicKeys": [{
                        "path": "/home/azurelabuser/.ssh/authorized_keys",
                        "keyData": "[parameters('sshPublicKey')]"
                    }]}
                }
            },
            "networkProfile": {
                "networkInterfaces": [{"id": rid("networkInterfaces", "public-backend-nic")}]}
        }
    })
    for suffix, principal in (
        ("public", f"[reference({vm_id[1:-1]},'2024-07-01','Full').identity.principalId]"),
        ("client", client_principal)
    ):
        resources.append({
            "type": "Microsoft.Authorization/roleAssignments", "apiVersion": "2022-04-01",
            "name": f"[guid({container_id[1:-1]},'{suffix}-evidence-writer')]",
            "scope": container_id, "dependsOn": [container_id, vm_id],
            "properties": {
                "roleDefinitionId": "[subscriptionResourceId('Microsoft.Authorization/roleDefinitions','ba92f5b4-2d11-453d-a403-e96b0029c9fe')]",
                "principalId": principal, "principalType": "ServicePrincipal"
            }
        })
    resources.append({
        "type": "Microsoft.Insights/diagnosticSettings", "apiVersion": "2021-05-01-preview",
        "name": "public-snat-access",
        "scope": "[resourceId('Microsoft.Network/applicationGateways','gateway')]",
        "dependsOn": [f"[resourceId('Microsoft.Storage/storageAccounts','{ACCOUNT}')]"],
        "properties": {
            "storageAccountId": f"[resourceId('Microsoft.Storage/storageAccounts','{ACCOUNT}')]",
            "logs": [{"category": "ApplicationGatewayAccessLog", "enabled": True}]
        }
    })
    template = {
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
        "contentVersion": "1.0.0.0", "parameters": {"sshPublicKey": {"type": "string"}},
        "resources": resources,
    }
    save(RUNTIME / "public-template.json", template)
    save(RUNTIME / "public-parameters.json", {
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#",
        "contentVersion": "1.0.0.0",
        "parameters": {"sshPublicKey": {"value": (
            pathlib.Path.home() / ".ssh" / "id_rsa.pub").read_text().strip()}}
    })


def gateway_body(raw, public_a, public_b, capacity=2):
    raw = json.loads(json.dumps(raw))
    props = raw["properties"]
    props["sku"]["capacity"] = capacity
    identifier = raw["id"]

    def child(collection, name):
        return f"{identifier}/{collection}/{name}"

    props["probes"].append({"name": "public-health", "properties": {
        "protocol": "Http", "host": "lab.invalid", "path": "/health",
        "port": 9080, "interval": 10, "timeout": 5, "unhealthyThreshold": 2,
        "pickHostNameFromBackendHttpSettings": False, "match": {"statusCodes": ["200"]}
    }})
    props["probes"].append({"name": "public-alt-health", "properties": {
        **props["probes"][-1]["properties"], "port": 9081
    }})
    for index, (name, port, address, backend_port, dedicated) in enumerate((
        ("public-pool", 8090, public_a, 8080, False),
        ("public-dedicated", 8091, public_a, 8080, True),
        ("public-alt", 8092, public_a, 8081, True),
        ("public-other", 8093, public_b, 8080, True),
        ("matched-private-pool", 8094, "10.216.2.4", 8080, False),
        ("matched-private-dedicated", 8095, "10.216.2.4", 8080, True)
    )):
        if any(item["name"] == name for item in props["httpListeners"]):
            raise RuntimeError(f"Refusing duplicate listener {name}")
        props["frontendPorts"].append({"name": name, "properties": {"port": port}})
        props["httpListeners"].append({"name": name, "properties": {
            "frontendIPConfiguration": {"id": child("frontendIPConfigurations", "public")},
            "frontendPort": {"id": child("frontendPorts", name)}, "protocol": "Http"
        }})
        props["backendAddressPools"].append({"name": name, "properties": {
            "backendAddresses": [{"ipAddress": address}]
        }})
        props["backendHttpSettingsCollection"].append({"name": name, "properties": {
            "port": backend_port, "protocol": "Http", "cookieBasedAffinity": "Disabled",
            "requestTimeout": 20, "dedicatedBackendConnection": dedicated,
            "probe": {"id": child("probes", "public-alt-health" if backend_port == 8081 else "public-health")}
        }})
        props["requestRoutingRules"].append({"name": name, "properties": {
            "ruleType": "Basic", "priority": 200 + index,
            "httpListener": {"id": child("httpListeners", name)},
            "backendAddressPool": {"id": child("backendAddressPools", name)},
            "backendHttpSettings": {"id": child("backendHttpSettingsCollection", name)}
        }})

    def clean(value):
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items()
                    if k not in ("etag", "provisioningState", "resourceGuid", "operationalState")}
        return [clean(v) for v in value] if isinstance(value, list) else value

    return clean({key: raw[key] for key in ("location", "tags", "properties")})
