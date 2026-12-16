#!/bin/bash
set -euo pipefail
if ! timeout 180 cloud-init status --wait; then
    if test -f /var/lib/appgw-tcp/bootstrap-recovered; then
        echo 'Initial cloud-init failed; explicit bounded bootstrap recovery recorded.'
    else
        echo 'BLOCKED: cloud-init failed without recovery proof' >&2
        exit 1
    fi
fi
systemctl is-active appgw-tcp-a appgw-tcp-b
ip -4 address show
curl --fail --silent http://10.216.1.4:9080/health
curl --fail --silent http://10.216.1.5:9080/health
curl --fail --silent 'http://10.216.1.4:8080/ok?op=readiness'
tcpdump --version | head -1
tshark --version | head -1
echo READY
