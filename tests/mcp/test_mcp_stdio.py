"""stdio 전송 끝까지: 서버를 하위 프로세스로 띄워 Claude Desktop·Code와 같은 경로로 부른다."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp")

from mcp.client.client import Client  # noqa: E402
from mcp.client.stdio import StdioServerParameters  # noqa: E402


async def test_stdio_server_demo_backend(tmp_path: Path) -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "housing_rag.mcp.server",
            "--backend",
            "demo",
            "--env-file",
            str(tmp_path / "missing.env"),  # 개발자의 .env(키·DB)를 읽지 않는다
            "--log-level",
            "WARNING",
        ],
        cwd=tmp_path,
    )
    async with Client(params, read_timeout_seconds=30) as client:
        tools = {t.name for t in (await client.list_tools()).tools}
        result = await client.call_tool(
            "get_competition_stats", {"region": "세종", "supply_types": ["신혼부부 특별공급"]}
        )
    assert tools == {
        "search_notice_evidence",
        "get_competition_stats",
        "get_commute_options",
        "get_data_version",
    }
    assert not result.is_error
    content = result.structured_content
    assert content is not None
    assert content["data_source"] == "demo"
    assert content["status"] == "ok"
    assert content["regions"][0] == "세종"  # 한글이 stdio를 거쳐도 깨지지 않는다
