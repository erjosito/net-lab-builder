# Application Gateway backend TCP experiment

## Objective and evidence boundary

Measure the HTTP/HTTPS Layer 7 proxy's backend connection reuse, idle lifetime,
TCP keepalive behavior, failure handling, and retry/duplicate-execution behavior.
This is not Application Gateway for Containers or the TCP/TLS Layer 4 proxy.
Results describe observed behavior of this deployment, not a contractual
service-wide guarantee.

Status: private-IP tests complete and restored. Public-IP extension authorized;
retain the private targets and original evidence for matched comparisons.

Execution authorization: the user approved this resource/budget envelope and
subsequently granted autonomy to repeat any necessary test. Repeats and refined
experiments within the existing topology, budget, and lifetime do not require
another approval prompt. Preserve failed attempts, use a materially corrected
plan and fresh bounded lease after an acceptance failure, and never extend the
resource lifetime or hide retries by renewing a lease.

The AzureNetworking vault's Application-Gateway service note was consulted.
It contains no prior findings for pooled backend idle timeout or keepalive
cadence. Public documentation confirms idle backend reuse but does not establish
the full pool eviction algorithm or Layer 7 TCP keepalive cadence.

## Resource and address plan

All resources are new, task-tagged, and contained in one unique resource group.
No pre-existing network, VM, gateway, or access policy is modified.

| Resource | Configuration |
| --- | --- |
| Region | Sweden Central |
| Application Gateway | Standard_v2; fixed capacity 1; HTTP/1.1 frontend baseline; no WAF |
| Public IPs | Two Standard static IPv4 addresses: gateway frontend and NAT egress |
| Virtual network | 10.216.0.0/16, isolated and unpeered |
| Gateway subnet | 10.216.0.0/24, dedicated to Application Gateway |
| Backend subnet | 10.216.1.0/24 |
| Backend VM | Ubuntu 22.04 LTS, Standard_B2ts_v2, SSH key authentication, no public IP |
| Disk | 30 GiB Standard SSD |
| NAT Gateway | Standard, backend subnet only, for package installation and test-client egress |
| Network security groups | Backend app/probe access only from gateway subnet; no public SSH |
| Diagnostics | Local pcaps and JSONL execution/socket logs, collected with bounded Run Command |

Two independent backend processes on the VM provide A/B targets on separate
ports and independent health endpoints. This tests target failover, not
independent VM or availability-zone failure. The test client runs on the VM,
connects to the gateway frontend, and is not part of the gateway-to-backend flow.
NAT is not in the measured backend path.

Use a programmable HTTP/1.1 server with explicit Content-Length framing,
complete request-body consumption, connection IDs, peer ports, operation IDs,
an execution ledger, and controlled close/reset/delay/streaming behavior.
Baseline backend idle timeout is longer than the observation window, the request
limit is high, and backend SO_KEEPALIVE is disabled. Never infer socket keepalive
configuration from system-wide sysctl values alone.

Health probes use separate ports. Capture all application-port traffic on the
actual VM NIC, verify packet-capture drop counters, and correlate TCP streams,
request IDs, client outcomes, and backend execution logs. Keep payloads synthetic.
Fault controls are local-only and are not exposed through the gateway.

## Cost and lifetime envelope

Read-only preflight on 2026-12-16:

- Standard_B1ls and Standard_B1s were not returned for Sweden Central.
- Standard_B2ts_v2 was returned with no subscription restrictions.
- Application Gateway regional quota had headroom.
- Azure CLI authentication worked without an Office/Microsoft 365 connection.
- Actual VM allocation remains unverified; validation and deployment can still
  fail due to live capacity. Do not silently substitute region or VM size.

Current public retail USD rates: Standard_v2 fixed charge $0.26/hour and
$0.008/capacity-unit-hour; Linux B2ts_v2 $0.0108/hour; Standard IPv4 public IP
$0.005/hour each; NAT Gateway published rate $0.045/hour plus $0.045/GB.
Disk, capacity-unit consumption, and transfer add charges. These are public
rates, not account-effective billing.

Low-traffic allowance: approximately $0.40-$0.60/hour, $2-$4 for the run.
Original approval: $5 and six hours. The user subsequently authorized an
autonomous public-IP extension with a **$20 total** ceiling. The extension uses
a **12-hour total lifetime**, measured from original resource creation
(2026-12-16 12:56:35 UTC), not a fresh 12 hours. Stop new experiments at hour
10. Retain the lab for review within that envelope; no deletion has started.
This is an operational allowance, not an Azure billing hard cap.

Sources:

- https://prices.azure.com/api/retail/prices
- https://azure.microsoft.com/en-us/pricing/details/azure-nat-gateway/
- https://learn.microsoft.com/en-us/azure/application-gateway/configuration-http-settings
- https://learn.microsoft.com/en-us/azure/application-gateway/application-gateway-faq

## Scenarios and acceptance gates

Each scenario has a separate bounded lease, maximum 60 minutes including restore,
150 tool calls, 6 named mutation actions, and 15 minutes for restore. Commands
are bounded to 20 minutes unless explicitly named otherwise. Start no new work
at 80% of a lease budget. Never renew a lease to disguise a retry.

### S1: Reuse, idle lifetime, and TCP keepalives

- Baseline: healthy A, stable settings, backend keepalive disabled, separate
  health port, no faults, synthetic HTTP requests fully consumed.
- Hypothesis: requests can share backend TCP streams; idle lifetime and keepalive
  traffic are empirical questions with no assumed numeric answer.
- Action: compare persistent and fresh frontend clients, obtain positively
  identified reused streams, then observe application-idle streams for 20 minutes.
  Test a bounded gap ladder and refine only an observed transition.
- Assertion: multiple operation IDs on one established stream prove reuse.
  Record gateway-originated FIN/RST relative to the last application byte.
  Identify keepalive sequence-number patterns separately from retransmissions.
- Evidence: pcap, capture counters, connection/request logs, timed client results.
- Stop: 40 minutes of measurement; reserve time for collection and restore.
- Restore: stop client/capture, remove any test fault rules, verify baseline GET.
- Limitation: no FIN/RST means survival through the window, not an infinite
  timeout. A new SYN alone does not prove an older pooled socket expired.

### S2: Stale sockets, FIN/RST races, and duplicate execution

- Baseline: verified reused streams and healthy A/B targets.
- Hypothesis: failure phase and HTTP method affect retry and client outcome.
- Action: scoped silent drop of an identified established flow; controlled FIN
  and RST; interrupt before delivery, after body consumption, and after ledger
  execution but before response. Compare GET and POST with operation IDs.
- Assertion: enumerate attempts and executions, elapsed time, selected targets,
  and final client result. A single successful response is not proof of one
  backend execution.
- Evidence: per-flow faults, pcap, durable execution ledger, client trace.
- Stop: fixed trial count; no production traffic or destructive real operations.
- Restore: remove exact owned fault rules, reset synthetic controls, prove A/B
  health and successful GET.

### S3: Establishment failures and stalled responses

- Baseline: healthy targets, known request-timeout setting.
- Hypothesis: refused SYNs, dropped SYNs, and different response-progress phases
  produce distinguishable timing and retry behavior.
- Action: compare refusal and scoped SYN drops; no response; delayed headers;
  partial body followed by stall; intermittent body chunks.
- Assertion: measure SYN retransmissions, failover, response timing/status, and
  whether the affected TCP connection subsequently remains reusable.
- Evidence: pcap plus server phase timestamps, request IDs, client trace.
- Stop: fixed small trial count with client deadlines shorter than lease reserve.
- Restore: remove exact rules, stop delayed requests, restore baseline settings,
  verify target health and GET.

### S4: Backpressure and pool behavior under bounded concurrency

- Baseline: healthy targets, no faults, baseline request framing.
- Hypothesis: slow readers and concurrency alter buffering and socket selection.
- Action: backend slow-read of a bounded upload, client slow-read of a bounded
  response, then small concurrency steps followed by idle observation.
- Assertion: record receive windows/zero-window probes when present, client/server
  progress, connection counts, request distribution, and subsequent retirement.
- Evidence: pcap, server connection counts, client timing, capture counters.
- Stop: at most 16 concurrent clients, 8 MiB per transfer, and 20 minutes total;
  this is not a throughput benchmark.
- Restore: terminate owned test clients, reset controls, verify baseline GET.

### S5: Health transitions and dedicated connection control

- Baseline: healthy A/B, default pooling, stable gateway configuration.
- Hypothesis: unhealthy targets and one-to-one frontend/backend mapping change
  new-request selection independently of existing in-flight requests.
- Action: fail only A's health endpoint and recover; separately enable dedicated
  backend connections and compare persistent/fresh frontend-client mapping.
- Assertion: record health-state timestamps, new versus in-flight request
  outcomes, selected targets, and observed connection mapping.
- Evidence: gateway backend-health output, pcap, client/server correlated logs.
- Stop: one transition per control and bounded convergence wait.
- Restore: healthy A/B, dedicated mode disabled, verify baseline GET.

## Optional follow-up, not initial acceptance gates

Backend HTTPS repetition, explicit deregistration/draining, generic packet loss,
MTU/MSS experiments, and independent-VM failures need separate scope if the
initial results do not justify them within the approved envelope. Do not append
them to an active scenario lease.

## Execution and cleanup

Before deployment, obtain approval for this envelope and create the ignored
task lease/inventory. Validate the VM configuration without claiming validation
guarantees capacity. Record every created resource and exact ownership tags.
Use explicit subscription arguments and do not switch shared cloud defaults.

Return PASS, FAIL, INCONCLUSIVE, or BLOCKED for each scenario promptly with
decisive evidence and restore state. An observed negative is a valid finding;
missing captures or ambiguous pool selection are not a PASS.

Collect decisive pcaps and ledgers before cleanup. Preview the exact deletion
inventory and verify it contains only task-created resources. Under the user's
standing cleanup authorization, delete those resources automatically after
testing, verify group/resource absence, and report any residuals. Never delete
pre-existing resources or grant broad new access to shared services.

## Public-IP extension

The user explicitly requested preserving the private-IP tests for comparison,
adding public-IP components, running the verifications, and only then revising
the blog. The $20 total budget and delegated implementation decisions authorize
this isolated extension; they do not authorize changes to shared resources.

Knowledge preflight: the AzureNetworking index and Application-Gateway service
note contain no numeric SNAT allocation or recycling findings. The current
[request-routing documentation](https://learn.microsoft.com/en-us/azure/application-gateway/how-application-gateway-works#how-an-application-gateway-routes-a-request)
states that public backends are reached using the frontend public IP. Azure
Load Balancer's documented default 1,024-port allocation must not be imported
as an Application Gateway limit. Pool retirement, local TCP TIME_WAIT, translated
port availability, and first observed allocator selection are different facts.

### Added resources and controls

- Same resource group and Sweden Central region; no new peering or shared routing.
- One Ubuntu public-backend VM, 30-GiB Standard SSD, starting with the cheapest
  viable B-series size after catalog and live validation.
- Dedicated subnet `10.216.2.0/24`, without a NAT Gateway or UDR. Private targets
  `10.216.2.4` and `.5` each receive a task-owned Standard public IPv4 address.
- Identical server code exposes IP A:8080, IP A:8081, and IP B:8080, with separate
  health ports. This separates destination-port and destination-IP effects.
- Preserve existing private listeners/targets. Also address the new server
  privately for a same-host, same-process public/private comparison.
- Task-only backend NSG allows application/probe ports from the gateway public
  IP and gateway subnet. No public SSH or fault-control endpoints.
- A private Standard_LRS storage account/container for evidence transfer and
  gateway access logs. Task VM identities receive blob access only to that
  task-created container. Credentials never enter scripts, files, or evidence.
- Additional listeners/settings, including dedicated backend mapping to force
  one backend TCP connection per frontend connection for port pressure.
- Fixed gateway capacities two and four, with access-log instance identities
  checked rather than inferred from private source addresses.
- No extra public IPv4 frontend is assumed supported. Verify current service
  limits; private and IPv6 frontends are not additional IPv4 SNAT source IPs.

Planning allowance: existing spend plus up to eight further hours at a
conservative $1.50/hour infrastructure/logging allowance remains below $20.
Verify current retail rates and allocation. Actual billing is not yet available.
Provisioning/reconfiguration: approximately 15-40 minutes; bounded experiments:
approximately 2-4 hours. Do not spend the remaining allowance chasing a limit
that cannot be isolated with this topology.

### P1: Source IP and matched public/private behavior

Baseline: all original targets healthy and no faults. Confirm gateway subnet
has no NAT Gateway, service endpoint, or UDR changing the intended path.
Compare peer addresses and backend connection IDs using identical requests,
settings, process, and request timeouts. Repeat idle observation, persistent
versus fresh frontend mapping, controlled FIN/RST, and SYN-drop timing.
Acceptance: capture confirms public peer source versus private peer source;
each timing assertion has a complete old-stream timeline, not just a new SYN.
Stop: 15 minutes measurement. Restore: remove exact owned faults, stop capture,
prove private/public GET and health. Preserve all prior evidence unchanged.

### P2: Translated-port pressure and destination independence

Baseline: fixed capacity two, healthy application/probe ports, dedicated backend
mapping, no faults, sufficient client/server file descriptors and memory.
Increase simultaneous held backend sockets in bounded steps through 8,192
connections, refreshing before observed idle retirement. Record translated
tuples, completed handshakes, HTTP outcomes, FD/memory/CPU state, gateway
instance identity, and private-path controls.
The first attempt exposed approximately 20-second dedicated idle retirement,
so corrected runs refresh every five seconds, enroll successful opens immediately
even while another open is pending, and reject any held backend-ID change.
Do not treat the initial attempt's cumulative frontend count as live backend count.
At a plateau, test the same destination IP/different port and a different IP.
Acceptance: a claimed per-instance ceiling requires attribution, repeatability,
failure on the exhausted tuple, working alternate-destination/private controls,
and absence of client/backend resource exhaustion.
Stop: 8,192 total held connections or 20 minutes, earlier on memory pressure,
capture loss, or unstable baseline. No plateau means a measured lower bound,
not proof of the maximum. Restore: close held sockets, stop load/capture, GET.

### P3: Instance count and frontend constraints

Baseline: P2 restored. Change configured capacity two to four, wait for
Succeeded/Healthy, and verify actual access-log instance distribution.
Repeat the bounded pressure sample and source-IP observation. Acceptance:
distinguish configured capacity from observed instances; compare per-instance
and aggregate live tuples rather than HTTP request counts. If neither run
exhausts SNAT, only scaling observations/lower bounds can be reported.
Verify the supported frontend IPv4 configuration count from official limits;
do not create an unsupported extra public frontend to mimic Load Balancer.
Stop: one scale-up and bounded comparison. Restore: capacity two, healthy
targets, no held test sockets. Allow 15 minutes for bounded restore.

### P4: FIN, RST, and SYN-timeout source-tuple recycling

Baseline: stable instances, clean public target, capture running, all other
target/probe paths healthy. Exercise known cohorts with backend-active FIN,
gateway-active FIN induced by closing dedicated frontend sockets, backend RST,
and scoped dropped SYNs. Capture the full teardown/timeout timeline and the
first later SYN/success reusing each identical public source IP:port and
destination IP:port. Check backend TIME_WAIT and capture counters.
Where genuine tuple exhaustion was established, hold other tuples occupied,
release a known cohort, and attempt replacements on a timed schedule.
For FIN/RST, retire approximately one quarter of stable held connections and
probe replacement cohorts at 0, 1, 5, 10, 15, 16, 17, 20, 30, 60, 120, 180,
220, 235, 239, 240, 241, 245 and 260 seconds. The first FIN run used the
earlier nine-point schedule; preserve its actual event timestamps.
For SYN timeout, fill with 3,072 attempted connections, then probe 64 at
61, 65, 70, 80, 90, 120, 180 and 240 seconds. The SYN-only drop affects
only the gateway public source and alternate application port; probes stay open.
Distinguish a new SYN ISN from retransmissions on the same translated tuple.
The first SYN attempt failed strict capture accounting (20,755 captured versus
20,758 received, zero kernel drops); its evidence remains rejected for exact
timing. The corrected sample adds a 90-second drain after all cohort responses,
then stops and verifies capture before removing the exact SYN fault in finally.
Use a new immutable scenario name; do not weaken the equality acceptance gate.
Acceptance: report exact observations and bounds separately. First observed
reuse is an upper bound on eligibility; absence of reuse does not prove a port
remained reserved. New unseen ports or failed saturation invalidate an exact
release-timer claim. Distinguish SYN reaching the backend from a completed
handshake to avoid mistaking backend TIME_WAIT rejection for platform SNAT.
Stop: 20 minutes per closure class, with a separate bounded scenario lease;
no unsupported claim if the allocator cannot be constrained.
Restore: exact fault removal, no surviving load/capture processes, verified
public/private traffic and all target health.

### P5: Dedicated idle retirement versus the HTTP request timeout

Baseline: capacity two, every target Healthy, public/private default and dedicated
listeners configured with HTTP request timeout 20 seconds, no held load.
Observation motivating the test: default pooled idle closes at approximately
60 seconds, while 4,770 completed dedicated connections in the first public
pressure capture closed at approximately 20 seconds idle.
Hypothesis: dedicated idle follows the HTTP timeout rather than the default
pool's fixed idle lifetime.
Temporarily change only public-dedicated requestTimeout to 40 seconds. Seed four
connections (public/private, default/dedicated), wait 85 seconds, then request again.
Required evidence: full capture, per-connection last response and first gateway FIN,
backend EOF, old/new IDs, exact before/after gateway configuration.
Acceptance: record the four measured idle intervals; approximately 40 seconds
public-dedicated versus 20 seconds private-dedicated supports the hypothesis,
while unchanged approximately 60-second default pools are the controls.
Stop: one intervention and 85-second sample; no retries under the same scenario.
Restore: original public-dedicated timeout 20, all targets Healthy, no load/capture.
