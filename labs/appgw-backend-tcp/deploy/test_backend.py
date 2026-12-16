import asyncio
import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch

from backend import Backend
from public_client import Channel, Experiment


class BackendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.backend = Backend("127.0.0.1", "test", 0, self.temp.name)
        self.server = await asyncio.start_server(self.backend.connection, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()
        await asyncio.sleep(0.02)
        self.backend.log.close()
        self.backend.db.close()
        self.temp.cleanup()

    async def request(self, reader, writer, target, body=b"", close=False):
        writer.write(
            f"POST {target} HTTP/1.1\r\nHost: test\r\nContent-Length: {len(body)}\r\n"
            f"Connection: {'close' if close else 'keep-alive'}\r\n\r\n".encode() + body
        )
        await writer.drain()
        header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
        length = int(next(line.split(b":", 1)[1] for line in header.split(b"\r\n")
                          if line.lower().startswith(b"content-length:")))
        return json.loads(await reader.readexactly(length))

    async def test_reuses_stream_and_consumes_full_body(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        first = await self.request(reader, writer, "/ok?op=one", b"a" * 4096)
        second = await self.request(reader, writer, "/ok?op=two", b"second", close=True)
        self.assertEqual(first["connection"], second["connection"])
        self.assertEqual((first["request"], second["request"]), (1, 2))
        self.assertEqual((first["bodyBytes"], second["bodyBytes"]), (4096, 6))
        self.assertEqual(await reader.read(), b"")
        writer.close()
        await writer.wait_closed()

    async def test_commits_execution_before_fin_without_response(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write(b"POST /execute-fin?op=committed HTTP/1.1\r\n"
                     b"Host: test\r\nContent-Length: 4\r\n\r\ndata")
        await writer.drain()
        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
        rows = self.backend.db.execute(
            "SELECT operation,method FROM executions"
        ).fetchall()
        self.assertEqual(rows, [("committed", "POST")])
        events = [json.loads(line) for line in (
            pathlib.Path(self.temp.name) / "test.jsonl").read_text().splitlines()]
        self.assertIn("executed", [event["event"] for event in events])
        writer.close()
        await writer.wait_closed()

    async def test_public_client_keeps_response_boundaries(self):
        channel = Channel("127.0.0.1", self.port)
        try:
            first = await channel.request("public-one")
            second = await channel.request("public-two")
            self.assertEqual((first["status"], second["status"]), (200, 200))
            self.assertEqual(first["body"]["connection"], second["body"]["connection"])
            self.assertEqual(second["body"]["operation"], "public-two")
            self.assertEqual(second["body"]["request"], 2)
        finally:
            await channel.close()

    async def test_public_client_records_non_json_gateway_error(self):
        async def gateway_error(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 504 Gateway Timeout\r\nContent-Length: 5\r\n\r\nerror")
            await writer.drain()
            writer.close()
            await writer.wait_closed()
        server = await asyncio.start_server(gateway_error, "127.0.0.1", 0)
        channel = Channel("127.0.0.1", server.sockets[0].getsockname()[1])
        try:
            result = await channel.request("expected-timeout")
            self.assertEqual(result["status"], 504)
            self.assertEqual(result["body"], "error")
        finally:
            await channel.close()
            server.close()
            await server.wait_closed()

    async def test_pressure_heartbeats_successes_while_an_open_is_pending(self):
        gate = asyncio.Event()
        original_sleep, original_wait = asyncio.sleep, asyncio.wait_for

        async def shortened_wait(awaitable, timeout):
            return await original_wait(awaitable, 0.001 if timeout > 2 else timeout)

        async def shortened_sleep(seconds):
            await original_sleep(0 if seconds == 35 else seconds)

        with patch("public_client.BASE", pathlib.Path(self.temp.name)):
            experiment = Experiment("unused", "pressure-hold-test")

        async def reply(channel, label, path="ok", deadline=75):
            index = experiment.channels.index(channel)
            if label == "open" and index == 127:
                await gate.wait()
            if label == "heartbeat":
                gate.set()
            result = {"status": 200, "body": {
                "connection": str(index), "peer": ["192.0.2.1", 1024 + index]
            }}
            channel.last = result
            return result

        try:
            with patch.object(experiment, "call", side_effect=reply), \
                    patch.object(experiment, "memory", return_value={
                        "availableKiB": 800000, "totalKiB": 1000000
                    }), \
                    patch("public_client.asyncio.wait_for", side_effect=shortened_wait), \
                    patch("public_client.asyncio.sleep", side_effect=shortened_sleep):
                result = await original_wait(experiment.pressure(8091, 128, None), 10)
            self.assertTrue(gate.is_set())
            self.assertEqual(result["held"], 128)
        finally:
            await experiment.finish()

    async def test_syn_recycle_cancels_later_cohorts_on_unexpected_success(self):
        with patch("public_client.BASE", pathlib.Path(self.temp.name)):
            experiment = Experiment("unused", "syn-cancel-test")
        before = asyncio.all_tasks()
        try:
            with patch.object(experiment, "once", return_value={"status": 200}):
                with self.assertRaisesRegex(RuntimeError, "exclusively time out"):
                    await experiment.syn_recycle()
            self.assertFalse([task for task in asyncio.all_tasks() - before if not task.done()])
        finally:
            await experiment.finish()


if __name__ == "__main__":
    unittest.main()
