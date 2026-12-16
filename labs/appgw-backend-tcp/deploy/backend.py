"""Synthetic HTTP/1.1 backend with socket identity and a durable execution ledger."""
import argparse
import asyncio
import datetime as dt
import json
import os
import pathlib
import socket
import sqlite3
import struct
import time
import urllib.parse
import uuid


class Backend:
    def __init__(self, address, name, control_port, directory,
                 app_port=8080, health_port=9080):
        self.address, self.name, self.control_port = address, name, control_port
        self.app_port, self.health_port = app_port, health_port
        self.healthy = True
        self.active = set()
        self.directory = pathlib.Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.log = (self.directory / f"{name}.jsonl").open("a", buffering=1)
        self.db = sqlite3.connect(self.directory / "ledger.sqlite")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS executions "
            "(operation TEXT, backend TEXT, connection TEXT, method TEXT, timestamp REAL)"
        )
        self.db.commit()

    def event(self, kind, **values):
        self.log.write(json.dumps({
            "utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "monotonic": time.monotonic(), "backend": self.name, "event": kind, **values
        }) + "\n")

    @staticmethod
    async def response(writer, body, status=200, close=False):
        if isinstance(body, str):
            body = body.encode()
        writer.write(
            f"HTTP/1.1 {status} {'OK' if status == 200 else 'Unavailable'}\r\n"
            f"Content-Length: {len(body)}\r\nContent-Type: application/json\r\n"
            f"Connection: {'close' if close else 'keep-alive'}\r\n\r\n".encode() + body
        )
        await writer.drain()

    async def auxiliary(self, reader, writer, control=False):
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            target = header.split(b" ", 2)[1].decode()
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(target).query)
            if control and "healthy" in query:
                self.healthy = query["healthy"][0] == "1"
                self.event("health-control", healthy=self.healthy)
            await self.response(writer, json.dumps({
                "backend": self.name, "healthy": self.healthy, "active": len(self.active)
            }), 200 if self.healthy or control else 503, close=True)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError) as exc:
            self.event("auxiliary-error", error=type(exc).__name__)
        finally:
            writer.close()
            await writer.wait_closed()

    async def connection(self, reader, writer):
        identifier = uuid.uuid4().hex
        sock = writer.get_extra_info("socket")
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 0)
        peer = writer.get_extra_info("peername")
        self.active.add(identifier)
        self.event("accept", connection=identifier, peer=peer,
                   local=writer.get_extra_info("sockname"),
                   keepalive=sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE))
        count = 0
        try:
            while True:
                header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3600)
                lines = header.decode("latin1").split("\r\n")
                method, target, version = lines[0].split(" ")
                headers = {}
                for line in lines[1:]:
                    if line:
                        key, value = line.split(":", 1)
                        headers[key.lower()] = value.strip()
                if "transfer-encoding" in headers:
                    raise ValueError("Lab baseline requires Content-Length, not chunked requests")
                length = int(headers.get("content-length", "0"))
                if not 0 <= length <= 8 * 1024 * 1024:
                    raise ValueError("Body length exceeds lab bound")
                url = urllib.parse.urlsplit(target)
                query = urllib.parse.parse_qs(url.query)
                operation = query.get("op", [headers.get("x-lab-operation", "none")])[0]
                count += 1
                self.event("headers", connection=identifier, operation=operation,
                           request=count, method=method, target=target, length=length,
                           trace=headers.get("x-appgw-trace-id"))
                if url.path == "/slow-read":
                    await asyncio.sleep(min(float(query.get("seconds", ["5"])[0]), 30))
                body = await asyncio.wait_for(reader.readexactly(length), 45)
                self.event("body-consumed", connection=identifier, operation=operation,
                           bytes=len(body))
                if url.path in ("/execute", "/execute-rst", "/execute-fin"):
                    self.db.execute("INSERT INTO executions VALUES (?,?,?,?,?)",
                                    (operation, self.name, identifier, method, time.time()))
                    self.db.commit()
                    self.event("executed", connection=identifier, operation=operation)
                if url.path in ("/rst", "/execute-rst"):
                    self.event("server-rst", connection=identifier, operation=operation)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    writer.transport.abort()
                    return
                if url.path == "/execute-fin":
                    self.event("server-fin-before-response", connection=identifier,
                               operation=operation)
                    return
                if url.path in ("/delay", "/stall"):
                    await asyncio.sleep(min(float(query.get("seconds", ["25"])[0]), 40))
                close = url.path == "/close" or headers.get("connection", "").lower() == "close"
                result = json.dumps({
                    "backend": self.name, "connection": identifier, "request": count,
                    "operation": operation, "method": method, "bodyBytes": len(body),
                    "peer": peer, "trace": headers.get("x-appgw-trace-id")
                }).encode()
                if url.path in ("/stream", "/large"):
                    chunks = min(max(int(query.get("chunks", ["5"])[0]), 1), 8192)
                    chunk = b"x" * 1024
                    writer.write(
                        f"HTTP/1.1 200 OK\r\nContent-Length: {chunks * len(chunk)}\r\n"
                        "Connection: keep-alive\r\n\r\n".encode()
                    )
                    for index in range(chunks):
                        writer.write(chunk)
                        await writer.drain()
                        if url.path == "/stream":
                            await asyncio.sleep(min(float(query.get("interval", ["6"])[0]), 10))
                    self.event("response-complete", connection=identifier, operation=operation,
                               bytes=chunks * len(chunk))
                else:
                    await self.response(writer, result, close=close)
                    self.event("response-complete", connection=identifier, operation=operation)
                if close:
                    self.event("server-fin-after-response", connection=identifier,
                               operation=operation)
                    return
        except asyncio.IncompleteReadError:
            self.event("peer-eof", connection=identifier)
        except (ConnectionError, asyncio.TimeoutError, ValueError, asyncio.LimitOverrunError) as exc:
            self.event("connection-error", connection=identifier,
                       error=type(exc).__name__, detail=str(exc))
        finally:
            self.active.discard(identifier)
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError as exc:
                self.event("close-error", connection=identifier, error=type(exc).__name__)
            self.event("closed", connection=identifier)

    async def run(self):
        app = await asyncio.start_server(
            self.connection, self.address, self.app_port, backlog=4096
        )
        health = await asyncio.start_server(self.auxiliary, self.address, self.health_port)
        control = await asyncio.start_server(
            lambda r, w: self.auxiliary(r, w, control=True), "127.0.0.1", self.control_port
        )
        self.event("ready", pid=os.getpid(), address=self.address)
        async with app, health, control:
            await asyncio.gather(app.serve_forever(), health.serve_forever(),
                                 control.serve_forever())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--address", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--control-port", type=int, required=True)
    parser.add_argument("--app-port", type=int, default=8080)
    parser.add_argument("--health-port", type=int, default=9080)
    parser.add_argument("--directory", default="/var/lib/appgw-tcp")
    args = parser.parse_args()
    asyncio.run(Backend(args.address, args.name, args.control_port, args.directory,
                        args.app_port, args.health_port).run())
