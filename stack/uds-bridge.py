#!/usr/bin/env python3
"""Offer Unix sockets as TCP ports on this container's own loopback.

    BRIDGES="8090=/run/llm-proxy/llm-proxy.sock,8092=/run/git-proxy/http.sock" uds-bridge

The proxies listen on Unix sockets that the container mounts. OpenAI clients and git only
speak TCP. The ports are bound to 127.0.0.1, so nothing outside the container can use them.
Standard library only.
"""
import asyncio
import os
import signal
import sys


def parse(spec):
    bridges = []
    for item in filter(None, (part.strip() for part in spec.split(","))):
        port, _, path = item.partition("=")
        if not port.isdigit() or not path.startswith("/"):
            raise SystemExit(f"uds-bridge: bad entry {item!r} (want PORT=/path/to.sock)")
        bridges.append((int(port), path))
    return bridges


async def pipe(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    # Pass on only the end of this direction: the other side may still be answering.
    if writer.can_write_eof():
        writer.write_eof()


def handler(path):
    async def handle(client_reader, client_writer):
        writers, tasks = [client_writer], []
        try:
            reader, writer = await asyncio.open_unix_connection(path)
            writers.append(writer)
            tasks = [asyncio.create_task(pipe(client_reader, writer)),
                     asyncio.create_task(pipe(reader, client_writer))]
            # The proxy decides when it is over; a client may keep its side open for ever.
            await tasks[1]
        except OSError as error:
            print(f"uds-bridge: {path}: {error}", file=sys.stderr, flush=True)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for writer in writers:
                writer.close()
    return handle


async def serve(bridges):
    stop = asyncio.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(name, stop.set)
    servers = [await asyncio.start_server(handler(path), "127.0.0.1", port) for port, path in bridges]
    print(f"uds-bridge: {', '.join(f'{port} -> {path}' for port, path in bridges) or 'no bridges'}",
          file=sys.stderr, flush=True)
    await stop.wait()
    for server in servers:
        server.close()


if __name__ == "__main__":
    asyncio.run(serve(parse(os.environ.get("BRIDGES", ""))))
