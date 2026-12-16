# Application Gateway backend TCP lab

## Objective

Measure backend TCP reuse, idle lifetime, keepalives, failure handling, retries,
duplicate execution, backpressure, and health transitions for HTTP Layer 7 proxying.

## Current checkpoint

- State: private baseline preserved; public/private comparison, two/four-instance
  pressure, FIN/RST recycling and dedicated-idle intervention captured.
  Corrected SYN and gateway-first FIN samples accepted. Live experiments finished;
  [Blog post published](https://github.com/erjosito/azure-networking-blog/blob/main/2026-12-appgw-backend-tcp/README.md)
  after user review.
- Last verified baseline: configured capacity restored to two; all ten backend
  target/settings combinations Healthy; completed test loads and captures stopped.
- Private findings: approximately 60-second pooled idle retirement; no idle
  keepalive observed; separate 60.004-second SYN establishment deadline;
  configured 20-second response timeout; execution can precede a client 502.
- Public comparison: frontend-IP SNAT confirmed; default pooled idle retirement
  60.006s public / 60.002s private; SYN-drop 504 at 60.005s / 60.006s.
- Capacity: 1,973 unchanged public backend sockets with two observed instances;
  4,016 with four; same-host private control held 6,818. Public source ports
  occupied per-instance 1,024-port blocks; one four-instance worker held exactly
  1,024 simultaneously. These are lab observations, not a universal SKU guarantee.
- Dedicated idle intervention: changing only public-dedicated HTTP requestTimeout
  20 to 40 moved gateway-first FIN to 40.001s. Private dedicated remained 20.002s;
  both defaults remained 60.000s. No intervening idle packets observed. Restored
  timeout 20 and all targets Healthy. This supports a relationship in this
  deployment, not a published universal idle-timeout guarantee.
- FIN: 508 retired tuples; 60 later reused. Four gateway-first FIN streams reused
  after 5.594-7.868s; 56 backend-first streams after 255.807-259.901s.
- RST: 510 retired tuples; 156 later reused after 271.332-281.551s.
  First observed reuse is an upper bound on eligibility, not an exact release
  timer; sparse replacement attempts and allocation choice affect these values.
- Gateway-first FIN follow-up: 508 retired, 440 reused after 6.044-280.513s
  (median 60.014s); both FIN directions observed for every reused stream.
- SYN: corrected sample accepted (21,309 captured / received, zero drops):
  2,048 distinct public tuples, 1,808 with new ISNs before the initial cohort
  completed, zero backend accepts. Observed new-ISN intervals 9.895-35.639s
  from the first SYN are not a post-504 release timer. Exact release timing
  remains INCONCLUSIVE. Initial mismatched capture is preserved and rejected.
- Task backend service timers now end two minutes before the original resource
  deadline; no lifetime extension. All ten targets Healthy and all nine
  listeners returned 200 after the controlled restart.
- Exact platform port-release timers remain unresolved; no further traffic is
  planned for the stated observations.
- Budget: user expanded total allowance to $20 and delegated extension decisions.
  Total resource lifetime is 12 hours from original creation, ending
  **2026-12-17 00:56 UTC**; stop new experiments two hours earlier.
- Resource/restore state at the last live checkpoint: retained, no deletion
  initiated. Publishing source and evidence does not revalidate live health.

## Designs studied

| Design | Status | Verdict | Evidence |
| --- | --- | --- | --- |
| Default private-IP HTTP pooling | Complete | PASS for measured reuse/idle assertions | [Idle](show-output/idle/summary.json), [corrected concurrency](show-output/concurrency_corrected/summary.json) |
| Dedicated private-IP connections | Complete | PASS for one-to-one mapping | [Health and mapping](show-output/health/summary.json) |
| Public/private source, pooling, idle and SYN deadline | Complete | PASS for matched observations | [Comparison](show-output/public-compare/comparison-summary.json) |
| Public pressure, capacity two | Corrected run complete | PASS for stable held tuples; not a universal maximum | [Per-instance correlation](show-output/public-capacity2-corrected/instance-summary.json) |
| Public pressure, capacity four | Complete and restored to two | PASS for scaling and observed 1,024-port blocks | [Per-instance correlation](show-output/public-capacity4/instance-summary.json) |
| Same-host private pressure | Complete | PASS for 6,818 held tuples; private maximum not established | [Private correlation](show-output/private-capacity2/instance-summary.json) |
| FIN recycling | Complete | PASS for observed reuse bounds, not a uniform timer | [Analysis](show-output/public-fin-recycle/analysis-summary.json) |
| Gateway-first FIN recycling | Complete | PASS for 440 observed reused tuples; not a uniform timer | [Analysis](show-output/public-frontfin-recycle/analysis-summary.json) |
| RST recycling | Complete | PASS for observed reuse bounds, not an exact timer | [Analysis](show-output/public-rst-recycle/analysis-summary.json) |
| SYN recycling | Corrected sample accepted | PASS for reuse observations; exact post-timeout release timer INCONCLUSIVE | [Analysis](show-output/public-syn-recycle-corrected/analysis-summary.json) |
| Dedicated idle parameter | Complete and restored | PASS for 20-to-40-second intervention and matched controls | [Analysis](show-output/dedicated-idle-timeout40/analysis-summary.json) |

Packet captures and backend execution ledgers are authoritative evidence.
Results will distinguish observations from documented guarantees.

## Evidence packaging

Readable summaries and capture counters are checked in beside the original
compressed evidence archives. Expanded logs and captures are ignored to avoid
duplicating over a gigabyte of generated files and exceeding GitHub's per-file
limit; they have not been deleted.

[Publication manifest](show-output/publication-manifest.json) records every
evidence file's size, SHA256 and containing archive. Files not already preserved
in the original archives, including later access-log exports and analyses, are
in [supplementary evidence](show-output/supplementary-evidence.tar.xz).
All extracted evidence is preserved in those verified archives; private runtime
inventories, credentials, management configuration and lease files are excluded.

Extract the original archives into `show-output`, then extract the supplementary
archive there to restore later exports before running the offline analyzers.
The manifest uses archive-relative member paths. Do not execute live controllers
against the historical resource names merely to reproduce an offline analysis.

## Public/private findings

| Question | Observed result | Qualification |
| --- | --- | --- |
| Source seen by backend | Public target sees gateway frontend public IP; private target sees gateway instance private IP | Matches [documented source selection](https://learn.microsoft.com/en-us/azure/application-gateway/how-application-gateway-works) |
| Default reuse | 12 requests over seven frontend sockets used two backend sockets, for both target types | A small mapping sample, not a pool-size limit |
| Dedicated reuse | Same request pattern used seven backend sockets, for both target types | Persistent frontend reused its associated backend |
| Default pooled idle | Approximately 60 seconds, gateway-first FIN, public and private | No idle keepalive activity observed before closure |
| Dedicated idle | Approximately 20 seconds with HTTP timeout 20; public-only change to 40 produced 40.001 seconds, with controls unchanged | Intervention supports dependency in this deployment, not a documented general contract |
| New-connection SYN drop | 504 at approximately 60 seconds, both target types | Distinct from configured HTTP timeout 20 |
| Public concurrency | 1,973 unchanged connections at two instances; 4,016 at four | At least one instance held exactly 1,024; near-plateaus are not universal maximums |
| Private concurrency | 6,818 unchanged connections at two instances | Same host and code; reason for final private plateau unresolved |
| Destination isolation controls | Different public IP, different destination port and private targets continued to work under pressure on the original public destination | Does not establish every destination's independent maximum |
| Extra frontend IPs | No extra public IPv4 added | Supported frontend constraints are not Load Balancer multi-public-IP SNAT configuration |

### Measuring ports per instance

Backend logs and packet captures establish the translated source IP:port.
Join backend `x-appgw-trace-id` to `AGWAccessLogs.TransactionId` to recover the
serving `InstanceId`, then count distinct simultaneously held backend tuples.
Backend connection IDs and five-second heartbeats detect replacement of held
connections. All snapshot connections joined successfully in the accepted
capacity runs.

In the four-instance sample the held counts were appgw_1=1,015, appgw_2=980,
appgw_3=1,024 and appgw_4=997. The full appgw_3 block was 2,048-3,071.
Instance identifiers and allocated blocks can change after scaling.

The [AppGW monitoring reference](https://learn.microsoft.com/en-us/azure/application-gateway/monitor-application-gateway-reference)
does not list used/allocated SNAT-port metrics. Its `UpstreamSourcePort` access-log
field differed from the translated public port in this lab; it matched the private
port. Do not equate that field, HTTP request counts or frontend connection counts
with public SNAT occupancy.

### Port recycling: observations rather than release constants

| Closure class | Retired tuples | Later reused | First observed reuse after teardown |
| --- | --- | --- | --- |
| Backend `/close` FIN sample, gateway-first subset | Part of 508 total | 4 | 5.594-7.868s |
| Backend `/close` FIN sample, backend-first subset | Part of 508 total | 56 | 255.807-259.901s |
| Backend RST | 510 | 156 | 271.332-281.551s |
| Dedicated frontend closed, gateway-first backend FIN | 508 | 440 | 6.044-280.513s; median 60.014s |

All reused FIN streams had FIN packets in both directions. The original FIN
sample's four early reuses were gateway-first, not incomplete half-closes.
Access-log correlation ruled out unchanged logged upstream tuples as the
explanation for those early reuses. The controlled gateway-first follow-up
confirmed that teardown direction deserves separate analysis.

These are first observed new SYNs with changed ISNs on identical public tuples,
not allocator introspection. Replacement requests were sparse and allocation
choice was not controlled. First reuse bounds eligibility from above; no reuse
does not prove a port remained reserved. Do not describe the late FIN/RST
observations as an exact four-minute platform timer.

For SYN drops, the corrected capture contains exactly 2,048 distinct public
tuples and 1,808 with multiple initial sequence numbers; no backend accepts.
Their second ISNs appeared 9.895-35.639s after first SYNs, before the initial
3,072-request cohort completed. New attempts can reuse public tuples while
client requests remain pending. A client-visible 504 is not a per-tuple release
timestamp, so an exact post-SYN-timeout release timer remains INCONCLUSIVE.

### Evidence corrections

The original public pressure attempt used 25-second heartbeats, exceeding the
newly observed 20-second dedicated idle. It is not accepted as a stable held
connection count. Corrected runs enroll each successful open immediately, use
five-second heartbeats and reject any held backend-ID change.

The first SYN-recycling attempt had three more packets received than captured;
zero kernel drops did not satisfy strict accounting. The accepted repeat added
a 90-second drain and stopped capture before restoring the fault:
21,309 captured / 21,309 received / zero drops.

Gateway-first FIN evidence retrieval initially failed during an SCP SSH banner
exchange. A fresh read-only recovery used one pinned SSH stream to retrieve the
original immutable client archive, matching its original size and SHA256.
No experiment was rerun to repair transport.

## Retained baseline

[Final verification](show-output/final-baseline.json): capacity two, public
dedicated HTTP timeout 20, all ten target/settings combinations Healthy and
all nine listeners returned 200. Both task VMs have no test load, capture,
monitor or DROP/REJECT rules. Management tunnels are closed. Backend services
stop two minutes before the existing resource deadline, not twelve hours after
their later installation/restart.

Resources remain for user review; deletion has not started. The approved
resource lifetime ends **2026-12-17 00:56 UTC**. Service shutdown does not itself
delete or stop billing for the gateway and other Azure resources.
