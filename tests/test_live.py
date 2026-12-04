"""Live tests: a real MCP client against a running server and real warehouses.

Skipped unless CQE_LIVE_URL and CQE_LIVE_TOKEN are set. They only read.

    CQE_LIVE_URL=http://127.0.0.1:8000/mcp CQE_LIVE_TOKEN=<jwt> uv run pytest tests/test_live.py -v
"""

import asyncio
import json
import os

import httpx2 as httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

URL, TOKEN = os.getenv("CQE_LIVE_URL"), os.getenv("CQE_LIVE_TOKEN")
pytestmark = pytest.mark.skipif(not (URL and TOKEN), reason="set CQE_LIVE_URL and CQE_LIVE_TOKEN")


def call(tool: str, arguments: dict | None = None, token: str | None = TOKEN):
    """Call one tool; return (is_error, parsed result or error text)."""

    async def go():
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with (
            httpx.AsyncClient(headers=headers, timeout=600) as http,
            streamable_http_client(URL, http_client=http) as streams,
            ClientSession(streams[0], streams[1]) as session,
        ):
            await session.initialize()
            return await session.call_tool(tool, arguments or {})

    result = asyncio.run(go())
    text = "\n".join(part.text for part in result.content if hasattr(part, "text"))
    if result.is_error:
        return True, text
    if result.structured_content is not None:
        content = result.structured_content
        return False, content.get("result", content) if isinstance(content, dict) else content
    try:
        return False, json.loads(text)
    except ValueError:
        return False, text


def engines() -> list[str]:
    return [entry["engine"] for entry in call("list_engines", token=None)[1]]


def test_health_endpoint():
    response = httpx.get(URL.rsplit("/mcp", 1)[0] + "/health", timeout=30)
    assert response.status_code == 200 and response.json()["status"] == "ok"


def test_engines_are_listed_without_a_token():
    assert engines()


def test_queries_need_a_token():
    is_error, message = call("list_databases", token=None)
    assert is_error and ("Authorization: Bearer" in message or "kerberos" in message.lower())


@pytest.mark.parametrize("engine", ["hive", "impala", "trino"])
def test_engine_end_to_end(engine):
    if engine not in engines():
        pytest.skip(f"{engine} is not enabled on this server")

    is_error, databases = call("list_databases", {"engine": engine})
    assert not is_error and "default" in databases

    is_error, result = call("run_query", {"engine": engine, "query": "select 1 as n"})
    assert not is_error and result["rows"] == [[1]] and result["engine"] == engine

    is_error, plan = call("explain_query", {"engine": engine, "query": "select 1 as n"})
    assert not is_error and plan

    is_error, message = call(
        "run_query", {"engine": engine, "query": "select * from default.no_such_table_x"}
    )
    assert is_error and "no_such_table_x" in message  # the engine's own error reaches the agent
