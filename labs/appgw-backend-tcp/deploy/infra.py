"""Generate the task-scoped ARM template after VM configuration preflight."""
import base64
import json
import pathlib

from control import ROOT, RUNTIME, TAGS, save

NETWORK_API = "2025-01-01"


def rid(kind, name):
    return f"[resourceId('Microsoft.Network/{kind}', '{name}')]"


def resource(kind, name, properties, depends=(), **extra):
    return {
        "type": f"Microsoft.Network/{kind}", "apiVersion": NETWORK_API,
        "name": name, "location": "swedencentral", "tags": TAGS,
        "properties": properties, "dependsOn": list(depends), **extra,
    }


def bootstrap():
    backend = base64.b64encode((ROOT / "backend.py").read_bytes()).decode()
    return f"""#!/bin/bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq tcpdump tshark python3 iptables
install -d -m 0755 /opt/appgw-tcp /var/lib/appgw-tcp
echo '{backend}' | base64 -d > /opt/appgw-tcp/backend.py
IFACE=$(ip -o route show default | awk '{{print $5; exit}}')
if ! ip -o -4 address show dev "$IFACE" | awk '{{print $4}}' | grep -Fxq '10.216.1.5/24'; then
    ip address add 10.216.1.5/24 dev "$IFACE"
fi
cat > /etc/systemd/system/appgw-tcp-a.service <<'UNIT'
[Unit]
After=network-online.target
[Service]
ExecStart=/usr/bin/python3 /opt/appgw-tcp/backend.py --address 10.216.1.4 --name A --control-port 9090
Restart=no
RuntimeMaxSec=21600
[Install]
WantedBy=multi-user.target
UNIT
cat > /etc/systemd/system/appgw-tcp-b.service <<'UNIT'
[Unit]
After=network-online.target
[Service]
ExecStart=/usr/bin/python3 /opt/appgw-tcp/backend.py --address 10.216.1.5 --name B --control-port 9091
Restart=no
RuntimeMaxSec=21600
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now appgw-tcp-a appgw-tcp-b
"""


def generate():
    resources = []
    for name in ("frontend-ip", "egress-ip"):
        resources.append(resource("publicIPAddresses", name, {
            "publicIPAllocationMethod": "Static", "publicIPAddressVersion": "IPv4"
        }, sku={"name": "Standard"}))
    resources.append(resource("natGateways", "egress", {
        "idleTimeoutInMinutes": 4,
        "publicIpAddresses": [{"id": rid("publicIPAddresses", "egress-ip")}]
    }, [rid("publicIPAddresses", "egress-ip")], sku={"name": "Standard"}))
    resources.append(resource("networkSecurityGroups", "backend-nsg", {
        "securityRules": [{
            "name": "AllowGateway", "properties": {
                "priority": 100, "direction": "Inbound", "access": "Allow",
                "protocol": "Tcp", "sourceAddressPrefix": "10.216.0.0/24",
                "sourcePortRange": "*", "destinationAddressPrefix": "*",
                "destinationPortRanges": ["8080", "9080"]
            }
        }]
    }))
    resources.append(resource("virtualNetworks", "network", {
        "addressSpace": {"addressPrefixes": ["10.216.0.0/16"]},
        "subnets": [
            {"name": "gateway", "properties": {"addressPrefix": "10.216.0.0/24"}},
            {"name": "backend", "properties": {
                "addressPrefix": "10.216.1.0/24",
                "natGateway": {"id": rid("natGateways", "egress")},
                "networkSecurityGroup": {"id": rid("networkSecurityGroups", "backend-nsg")}
            }}
        ]
    }, [rid("natGateways", "egress"), rid("networkSecurityGroups", "backend-nsg")]))
    backend_subnet = "[resourceId('Microsoft.Network/virtualNetworks/subnets','network','backend')]"
    gateway_subnet = "[resourceId('Microsoft.Network/virtualNetworks/subnets','network','gateway')]"
    resources.append(resource("networkInterfaces", "backend-nic", {
        "ipConfigurations": [
            {"name": "primary", "properties": {
                "primary": True, "privateIPAddress": "10.216.1.4",
                "privateIPAllocationMethod": "Static", "subnet": {"id": backend_subnet}
            }},
            {"name": "secondary", "properties": {
                "primary": False, "privateIPAddress": "10.216.1.5",
                "privateIPAllocationMethod": "Static", "subnet": {"id": backend_subnet}
            }}
        ]
    }, [rid("virtualNetworks", "network")]))
    resources.append({
        "type": "Microsoft.Compute/virtualMachines", "apiVersion": "2024-07-01",
        "name": "backend", "location": "swedencentral", "tags": TAGS,
        "dependsOn": [rid("networkInterfaces", "backend-nic")],
        "properties": {
            "hardwareProfile": {"vmSize": "Standard_B2ts_v2"},
            "storageProfile": {
                "imageReference": {
                    "publisher": "Canonical", "offer": "0001-com-ubuntu-server-jammy",
                    "sku": "22_04-lts-gen2", "version": "latest"
                },
                "osDisk": {"name": "backend-os", "createOption": "FromImage",
                           "diskSizeGB": 30, "managedDisk": {"storageAccountType": "StandardSSD_LRS"}}
            },
            "osProfile": {
                "computerName": "backend", "adminUsername": "azurelabuser",
                "customData": base64.b64encode(bootstrap().encode()).decode(),
                "linuxConfiguration": {
                    "disablePasswordAuthentication": True,
                    "ssh": {"publicKeys": [{
                        "path": "/home/azurelabuser/.ssh/authorized_keys",
                        "keyData": "[parameters('sshPublicKey')]"
                    }]}
                }
            },
            "networkProfile": {"networkInterfaces": [{"id": rid("networkInterfaces", "backend-nic")}]}
        }
    })
    gateway_id = "[resourceId('Microsoft.Network/applicationGateways','gateway')]"

    def child(collection, name):
        return f"[concat(resourceId('Microsoft.Network/applicationGateways','gateway'),'/{collection}/{name}')]"

    modes = [("solo", 8080, False, ["10.216.1.4"]),
             ("pair", 8081, False, ["10.216.1.4", "10.216.1.5"]),
             ("dedicated", 8082, True, ["10.216.1.4"])]
    props = {
        "sku": {"name": "Standard_v2", "tier": "Standard_v2", "capacity": 1},
        "enableHttp2": False,
        "gatewayIPConfigurations": [{"name": "gateway", "properties": {"subnet": {"id": gateway_subnet}}}],
        "frontendIPConfigurations": [{"name": "public", "properties": {
            "publicIPAddress": {"id": rid("publicIPAddresses", "frontend-ip")}
        }}],
        "frontendPorts": [], "httpListeners": [], "backendAddressPools": [],
        "backendHttpSettingsCollection": [], "requestRoutingRules": [],
        "probes": [{"name": "health", "properties": {
            "protocol": "Http", "host": "lab.invalid", "path": "/health",
            "port": 9080, "interval": 10, "timeout": 5, "unhealthyThreshold": 2,
            "pickHostNameFromBackendHttpSettings": False,
            "match": {"statusCodes": ["200"]}
        }}]
    }
    for index, (mode, port, dedicated, addresses) in enumerate(modes):
        props["frontendPorts"].append({"name": mode, "properties": {"port": port}})
        props["httpListeners"].append({"name": mode, "properties": {
            "frontendIPConfiguration": {"id": child("frontendIPConfigurations", "public")},
            "frontendPort": {"id": child("frontendPorts", mode)}, "protocol": "Http"
        }})
        props["backendAddressPools"].append({"name": mode, "properties": {
            "backendAddresses": [{"ipAddress": address} for address in addresses]
        }})
        props["backendHttpSettingsCollection"].append({"name": mode, "properties": {
            "port": 8080, "protocol": "Http", "cookieBasedAffinity": "Disabled",
            "requestTimeout": 20, "dedicatedBackendConnection": dedicated,
            "probe": {"id": child("probes", "health")}
        }})
        props["requestRoutingRules"].append({"name": mode, "properties": {
            "ruleType": "Basic", "priority": 100 + index,
            "httpListener": {"id": child("httpListeners", mode)},
            "backendAddressPool": {"id": child("backendAddressPools", mode)},
            "backendHttpSettings": {"id": child("backendHttpSettingsCollection", mode)}
        }})
    resources.append(resource("applicationGateways", "gateway", props,
                              [rid("virtualNetworks", "network"),
                               rid("publicIPAddresses", "frontend-ip")]))
    template = {
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
        "contentVersion": "1.0.0.0",
        "parameters": {"sshPublicKey": {"type": "string"}},
        "resources": resources,
        "outputs": {
            "frontend": {"type": "string", "value": "[reference(resourceId('Microsoft.Network/publicIPAddresses','frontend-ip')).ipAddress]"},
            "gateway": {"type": "string", "value": gateway_id}
        }
    }
    save(RUNTIME / "template.json", template)
    save(RUNTIME / "parameters.json", {
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#",
        "contentVersion": "1.0.0.0",
        "parameters": {"sshPublicKey": {"value": (
            pathlib.Path.home() / ".ssh" / "id_rsa.pub").read_text().strip()}}
    })


if __name__ == "__main__":
    generate()
