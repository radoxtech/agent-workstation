import asyncio
import importlib.util
import tempfile
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("uds_bridge", Path(__file__).parents[2] / "stack/uds-bridge.py")
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


def talk(server, client):
    """Runs client(reader, writer) through a bridge to a Unix server."""
    async def run():
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:  # short: socket paths are limited
            path = f"{directory}/s"
            if server:
                await asyncio.start_unix_server(server, path)
            tcp = await asyncio.start_server(bridge.handler(path), "127.0.0.1", 0)
            reader, writer = await asyncio.open_connection(*tcp.sockets[0].getsockname())
            try:
                return await asyncio.wait_for(client(reader, writer), 5)
            finally:
                writer.close()
    return asyncio.run(run())


def test_an_answer_arrives_after_the_client_has_finished_sending():
    async def server(reader, writer):
        data = await reader.read()  # until the end of the request
        await asyncio.sleep(0.05)
        writer.write(b"got " + data)
        writer.close()

    async def client(reader, writer):
        writer.write(b"x" * 200_000)
        writer.write_eof()
        return await reader.read()

    assert talk(server, client) == b"got " + b"x" * 200_000


def test_the_server_ends_the_connection_while_the_client_waits():
    async def server(reader, writer):
        writer.write(b"no")
        writer.close()

    async def client(reader, writer):
        return await reader.read()  # sends nothing and keeps its side open

    assert talk(server, client) == b"no"


def test_a_missing_proxy_closes_the_connection():
    async def client(reader, writer):
        return await reader.read()

    assert talk(None, client) == b""


def test_parse():
    assert bridge.parse("1=/a, 2=/b") == [(1, "/a"), (2, "/b")]
    for bad in ("x=/a", "1=a", "1"):
        with pytest.raises(SystemExit):
            bridge.parse(bad)
