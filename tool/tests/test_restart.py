"""The SQLite file survives a restart of the real tool server.

Starts `python -m src.server` as a subprocess on a free local port with
RESERVATION_DB set, books over MCP, stops the process, starts a new one on
the same file, and reads the booking back.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from mcp import Client
from mcp.client.streamable_http import streamable_http_client

TOOL_DIR = Path(__file__).resolve().parents[1]
MONDAY = "2030-01-07"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def running_tool(db_path: Path):
    port = _free_port()
    env = {**os.environ, "PORT": str(port), "RESERVATION_DB": str(db_path)}
    proc = subprocess.Popen(
        [sys.executable, "-m", "src.server"],
        cwd=TOOL_DIR,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("the tool server exited on start")
            with socket.socket() as probe:
                probe.settimeout(0.5)
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.2)
        else:
            raise RuntimeError("the tool server did not start")
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


async def _call(url: str, name: str, arguments: dict):
    async with Client(streamable_http_client(url)) as client:
        result = await client.call_tool(name, arguments)
    return result


def _data(result) -> dict:
    return json.loads(result.content[0].text)


def call(url: str, name: str, arguments: dict):
    return asyncio.run(_call(url, name, arguments))


def test_booking_survives_a_tool_restart(tmp_path):
    db = tmp_path / "reservations.db"

    with running_tool(db) as url:
        booked = call(
            url,
            "book_reservation",
            {"customer_name": "Restart Test", "date": MONDAY, "time": "10:00"},
        )
        assert not booked.is_error
        reservation_id = _data(booked)["id"]

    with running_tool(db) as url:
        fetched = call(url, "get_reservation", {"reservation_id": reservation_id})
        assert not fetched.is_error
        assert _data(fetched)["id"] == reservation_id
        assert _data(fetched)["time"] == "10:00"

        again = call(
            url,
            "book_reservation",
            {"customer_name": "Someone Else", "date": MONDAY, "time": "10:00"},
        )
        assert again.is_error, "the slot booked before the restart must still be taken"
