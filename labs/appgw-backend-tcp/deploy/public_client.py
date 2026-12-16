"""Connection-aware HTTP/1.1 comparisons and bounded translated-port pressure."""
import argparse
import asyncio
import collections
import datetime as dt
import json
import pathlib
import time

BASE = pathlib.Path("/var/lib/appgw-tcp")


class Channel:
    def __init__(self, frontend, port):
        self.frontend, self.port = frontend, port
        self.reader = self.writer = None
        self.lock = asyncio.Lock()
        self.last = None
        self.close_error = None

    async def request(self, operation, path="ok", deadline=75):
        started = time.monotonic()
        async with self.lock:
            async def exchange():
                if self.writer is None:
                    self.reader, self.writer = await asyncio.open_connection(self.frontend, self.port)
                self.writer.write(
                    f"GET /{path}?op={operation} HTTP/1.1\r\nHost: lab.invalid\r\n"
                    "Connection: keep-alive\r\nContent-Length: 0\r\n\r\n".encode()
                )
                await self.writer.drain()
                raw = await self.reader.readuntil(b"\r\n\r\n")
                lines = raw.decode("latin1").split("\r\n")
                status = int(lines[0].split()[1])
                headers = dict(line.lower().split(":", 1) for line in lines[1:] if ":" in line)
                if "content-length" in headers:
                    body = await self.reader.readexactly(int(headers["content-length"]))
                elif headers.get("transfer-encoding", "").strip() == "chunked":
                    parts = []
                    while True:
                        length = int((await self.reader.readline()).split(b";", 1)[0], 16)
                        if length == 0:
                            if await self.reader.readline() != b"\r\n":
                                raise ValueError("Unexpected HTTP trailer")
                            break
                        parts.append(await self.reader.readexactly(length))
                        if await self.reader.readexactly(2) != b"\r\n":
                            raise ValueError("Invalid chunk terminator")
                    body = b"".join(parts)
                else:
                    raise ValueError("Response lacks persistent HTTP framing")
                result = {
                    "operation": operation, "port": self.port, "status": status,
                    "utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "elapsed": time.monotonic() - started,
                    "frontendSocket": self.writer.get_extra_info("sockname"),
                    "body": json.loads(body) if status == 200 else body[:200].decode(errors="replace")
                }
                self.last = result
                return result
            return await asyncio.wait_for(exchange(), deadline)

    async def close(self):
        if self.writer:
            self.writer.close()
            try:
                await asyncio.wait_for(self.writer.wait_closed(), 2)
            except (ConnectionError, asyncio.TimeoutError) as error:
                self.close_error = type(error).__name__


class Experiment:
    def __init__(self, frontend, name):
        self.frontend, self.name = frontend, name
        self.root = BASE / name
        self.root.mkdir(exist_ok=False)
        self.log = (self.root / "client.jsonl").open("a", buffering=1)
        self.sequence = 0
        self.channels = []
        self.outcomes = collections.Counter()
        self.request_count = 0

    def channel(self, port):
        value = Channel(self.frontend, port)
        self.channels.append(value)
        return value

    def event(self, **data):
        self.log.write(json.dumps({
            "utc": dt.datetime.now(dt.timezone.utc).isoformat(), **data
        }) + "\n")

    async def call(self, channel, label, path="ok", deadline=75):
        self.sequence += 1
        operation = f"{self.name}-{label}-{self.sequence}"
        try:
            result = await channel.request(operation, path, deadline)
        except (ConnectionError, asyncio.TimeoutError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError, ValueError) as error:
            result = {"operation": operation, "port": channel.port,
                      "error": type(error).__name__, "detail": str(error)}
        self.request_count += 1
        self.outcomes[str(result.get("status", result.get("error")))] += 1
        self.event(kind="request", label=label, **result)
        return result

    async def once(self, port, label):
        channel = self.channel(port)
        try:
            return await self.call(channel, label)
        finally:
            await channel.close()

    async def readiness(self):
        results = await asyncio.gather(*(
            self.once(port, "readiness")
            for port in (8080, 8081, 8082, 8090, 8091, 8092, 8093, 8094, 8095)
        ))
        if any(result.get("status") != 200 for result in results):
            raise RuntimeError("Original or new listener failed readiness")

    async def compare(self):
        await self.readiness()
        for port in (8090, 8091, 8094, 8095):
            for _ in range(6):
                await self.once(port, "fresh")
            channel = self.channel(port)
            for _ in range(6):
                result = await self.call(channel, "persistent")
                if result.get("status") != 200:
                    raise RuntimeError("Connection mapping baseline failed")
            await channel.close()
        idle = [self.channel(port) for port in (8090, 8094)]
        seeded = [await self.call(ch, "idle-seed") for ch in idle]
        self.event(kind="idle-start")
        await asyncio.sleep(85)
        after = [await self.call(ch, "idle-after") for ch in idle]
        for first, last in zip(seeded, after):
            if first.get("status") != 200 or last.get("status") != 200:
                raise RuntimeError("Idle comparison failed client baseline")
            self.event(kind="idle-comparison", port=first["port"],
                       old=first["body"]["connection"], new=last["body"]["connection"])
        for channel in idle:
            await channel.close()
        for port in (8091, 8095):
            for path in ("close", "execute-fin", "execute-rst"):
                channel = self.channel(port)
                result = await self.call(channel, path, path)
                expected = 200 if path == "close" else 502
                if result.get("status") != expected:
                    raise RuntimeError(f"{port}/{path}: expected {expected}")
                await channel.close()

    async def syn(self):
        results = await asyncio.gather(
            self.once(8091, "public-syn-drop"),
            self.once(8095, "private-syn-drop")
        )
        if any(item.get("status") != 504 for item in results):
            raise RuntimeError("SYN-drop comparison did not produce both expected 504s")

    async def idle(self):
        await self.readiness()
        channels = [self.channel(port) for port in (8090, 8091, 8094, 8095)]
        seeded = [await self.call(channel, "idle-seed") for channel in channels]
        self.event(kind="idle-start")
        await asyncio.sleep(85)
        after = [await self.call(channel, "idle-after") for channel in channels]
        if any(row.get("status") != 200 for row in seeded + after):
            raise RuntimeError("Public/private default/dedicated idle baseline failed")
        for first, last in zip(seeded, after):
            self.event(kind="idle-comparison", port=first["port"],
                       old=first["body"]["connection"], new=last["body"]["connection"])

    async def syn_recycle(self):
        started = time.monotonic()
        async def wave(delay, size):
            await asyncio.sleep(max(0, delay - (time.monotonic() - started)))
            self.event(kind="syn-wave-start", delay=delay, size=size)
            results = await asyncio.gather(*(
                self.once(8092, f"syn-wave-{delay}") for _ in range(size)
            ))
            outcomes = collections.Counter(str(value.get("status", value.get("error")))
                                           for value in results)
            self.event(kind="syn-wave-end", delay=delay, outcomes=dict(outcomes))
            if any(value.get("status") != 504 for value in results):
                raise RuntimeError("SYN recycling wave did not exclusively time out at gateway")
        cohorts = [(0, 3072)] + [(delay, 64) for delay in (61, 65, 70, 80, 90, 120, 180, 240)]
        tasks = [asyncio.create_task(wave(delay, size)) for delay, size in cohorts]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        self.event(kind="syn-drain-start", seconds=90)
        await asyncio.sleep(90)
        self.event(kind="syn-drain-end")

    @staticmethod
    def memory():
        import resource
        values = {line.split(":")[0]: int(line.split()[1])
                  for line in pathlib.Path("/proc/meminfo").read_text().splitlines()}
        return {"availableKiB": values["MemAvailable"], "totalKiB": values["MemTotal"],
                "maxRssKiB": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}

    async def pressure(self, port, ceiling, release):
        held = []
        identities = {}
        heartbeat_failed = asyncio.Event()
        stop = asyncio.Event()
        async def heartbeat():
            while not stop.is_set():
                began = time.monotonic()
                for offset in range(0, len(held), 128):
                    if stop.is_set():
                        return
                    batch = list(held[offset:offset + 128])
                    replies = await asyncio.gather(*(self.call(ch, "heartbeat") for ch in batch))
                    if any(reply.get("status") != 200 for reply in replies):
                        heartbeat_failed.set()
                        return
                    if any(reply["body"]["connection"] != identities[ch]
                           for ch, reply in zip(batch, replies)):
                        self.event(kind="stop", reason="held-backend-connection-changed")
                        heartbeat_failed.set()
                        return
                try:
                    await asyncio.wait_for(stop.wait(), max(1, 5 - (time.monotonic() - began)))
                except asyncio.TimeoutError:
                    continue
        keeper = asyncio.create_task(heartbeat())
        plateau = False
        try:
            for target in (128, 512, 1024, 1536, 2048, 3072, 4096, 6144, 8192):
                target = min(target, ceiling)
                while len(held) < target:
                    if heartbeat_failed.is_set():
                        raise RuntimeError("Held connections changed during pressure")
                    memory = self.memory()
                    if memory["availableKiB"] < max(131072, memory["totalKiB"] * 0.15):
                        self.event(kind="stop", reason="client-memory", **memory)
                        raise RuntimeError("Memory stop threshold; not a SNAT ceiling")
                    channels = [self.channel(port) for _ in range(min(64, target - len(held)))]
                    async def open_one(channel):
                        response = await self.call(channel, "open")
                        if response.get("status") == 200:
                            held.append(channel)
                            identities[channel] = response["body"]["connection"]
                            return True
                        else:
                            await channel.close()
                            return False
                    accepted = await asyncio.gather(*(open_one(ch) for ch in channels))
                    plateau = not all(accepted)
                    if plateau:
                        break
                tuples = {(ch.last["body"]["peer"][0], ch.last["body"]["peer"][1])
                          for ch in held}
                self.event(kind="pressure-stage", target=target, held=len(held),
                           distinctPeerTuples=len(tuples), plateauCandidate=plateau,
                           memory=self.memory())
                print(f"PRESSURE_STAGE target={target} held={len(held)} tuples={len(tuples)} "
                      f"plateau={plateau}", flush=True)
                controls = await asyncio.gather(*(
                    self.once(value, "destination-control")
                    for value in (8082, 8092, 8093, 8095)
                ))
                if any(value.get("status") != 200 for value in controls):
                    raise RuntimeError("Alternate-destination/private control failed")
                if plateau or target == ceiling:
                    break
            await asyncio.sleep(35)
            if heartbeat_failed.is_set():
                raise RuntimeError("Steady held connections failed")
            self.event(kind="held-snapshot", connections=[
                {"connection": ch.last["body"]["connection"],
                 "peer": ch.last["body"]["peer"], "trace": ch.last["body"].get("trace")}
                for ch in held
            ])
            if release:
                stop.set()
                await keeper
                if heartbeat_failed.is_set():
                    raise RuntimeError("Held connections failed before controlled release")
                selected = held[:min(1024, max(32, len(held) // 4))]
                retired = [ch.last["body"]["peer"] for ch in selected]
                del held[:len(selected)]
                delays = (0, 1, 5, 10, 15, 16, 17, 20, 30, 60, 120, 180,
                          220, 235, 239, 240, 241, 245, 260)
                self.event(kind="release-start", mode=release, retired=retired,
                           plateauEstablished=False, plateauCandidate=plateau,
                           replacementDelays=delays)
                for channel in selected:
                    if release != "frontend-fin":
                        result = await self.call(channel, "release", "close" if release == "fin" else "rst")
                        if result.get("status") != (200 if release == "fin" else 502):
                            raise RuntimeError("Controlled backend retirement did not produce expected response")
                    await channel.close()
                stop = asyncio.Event()
                keeper = asyncio.create_task(heartbeat())
                began = time.monotonic()
                async def replacement(delay):
                    await asyncio.sleep(delay)
                    channels = [self.channel(port) for _ in range(max(1, len(selected) // len(delays)))]
                    async def open_replacement(channel):
                        response = await self.call(channel, f"replacement-{delay}")
                        if response.get("status") == 200:
                            held.append(channel)
                            identities[channel] = response["body"]["connection"]
                            self.event(kind="replacement", sinceRelease=time.monotonic() - began,
                                       reusedRetiredTuple=response["body"]["peer"] in retired,
                                       peer=response["body"]["peer"], delay=delay)
                        else:
                            await channel.close()
                    await asyncio.gather(*(open_replacement(ch) for ch in channels))
                await asyncio.gather(*(replacement(delay) for delay in delays))
                if heartbeat_failed.is_set():
                    raise RuntimeError("Unreleased backend connections changed during recycling")
                self.event(kind="recycle-end", held=len(held), distinctPeerTuples=len({
                    tuple(ch.last["body"]["peer"]) for ch in held
                }))
            return {"held": len(held), "plateauCandidate": plateau,
                    "exactSnatLimitEstablished": False}
        finally:
            stop.set()
            await keeper
            await asyncio.gather(*(ch.close() for ch in held))

    async def finish(self):
        await asyncio.gather(*(channel.close() for channel in self.channels))
        for channel in self.channels:
            if channel.close_error:
                self.event(kind="close-warning", port=channel.port, error=channel.close_error)
        summary = {"name": self.name, "requests": self.request_count,
                   "outcomes": dict(self.outcomes)}
        (self.root / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
        self.log.close()
        print("CLIENT_SUMMARY=" + json.dumps(summary), flush=True)


async def main(args):
    experiment = Experiment(args.frontend, args.run or ("public-" + args.scenario))
    try:
        if args.scenario == "readiness":
            await experiment.readiness()
        elif args.scenario == "compare":
            await experiment.compare()
        elif args.scenario == "syn":
            await experiment.syn()
        elif args.scenario == "syn-recycle":
            await experiment.syn_recycle()
        elif args.scenario == "idle":
            await experiment.idle()
        else:
            await experiment.pressure(args.port, args.ceiling, args.release)
    finally:
        await experiment.finish()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--frontend", required=True)
    parser.add_argument("--run")
    parser.add_argument("--scenario", choices=("readiness", "compare", "syn", "syn-recycle", "pressure", "idle"),
                        required=True)
    parser.add_argument("--port", type=int, default=8091)
    parser.add_argument("--ceiling", type=int, choices=(128, 512, 1024, 1536, 2048, 3072,
                                                     4096, 6144, 8192), default=8192)
    parser.add_argument("--release", choices=("fin", "rst", "frontend-fin"))
    asyncio.run(main(parser.parse_args()))
