"""Acquisition and title discovery over MCP stdio with explicit CLI grants."""

import asyncio
import sys
from pathlib import Path

import pytest
from an_testkit.research import FIXTURE

from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.research_app import read_json
from aletheia_nexus.research_ask import main as authorize_main

pytest.importorskip("mcp")
from mcp import Client, StdioServerParameters

pytestmark = pytest.mark.mcp


def _acquisition_client(papers, workspace, helper, *inputs):
    params = StdioServerParameters(
        command=sys.executable,
        env={
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        args=[
            str(helper),
            *map(str, inputs),
            "serve",
            "--allow-dir",
            str(papers),
            "--workspace",
            str(workspace),
            "--enable-acquisition",
        ],
    )
    return Client(params, read_timeout_seconds=30)


@pytest.fixture
def grant(capsys):
    def authorize(challenge):
        path = Path(challenge["authorization_request"])
        payload = read_json(path)
        assert (
            authorize_main(
                ["authorize", str(path), "--approve-fingerprint", payload["binding"]]
            )
            == 0
        )
        return capsys.readouterr().out.strip().splitlines()[-1]

    return authorize


@pytest.mark.slow
def test_sdk_public_acquisition_authorization_and_resume(tmp_path, grant, monkeypatch):
    papers, workspace = tmp_path / "论文", tmp_path / "结果"
    papers.mkdir()
    original = papers / "自编原始.pdf"
    doi = "10.5555/mcp-acquisition"
    FIXTURE["_write_pdf"](
        original,
        [[(50, 730, 15, "Self-authored acquisition SDK fixture"), (50, 680, 12, doi)]],
        title="Self-authored acquisition SDK fixture",
    )
    FIXTURE["_sidecar"](original, doi)
    before = sha256_file(original)
    marker = tmp_path / "mock-network-calls.txt"
    helper = Path(__file__).parent / "helpers/mcp_public_acquisition_server.py"
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)

    async def run():
        async with _acquisition_client(
            papers, workspace, helper, original, marker
        ) as client:
            payload = {"papers": [{"doi": doi}]}
            preview = (
                await client.call_tool("acquire_documents", payload)
            ).structured_content
            assert preview["status"] == "AUTHORIZATION_REQUIRED" and not marker.exists()
            token = grant(preview)
            started = (
                await client.call_tool(
                    "acquire_documents", {**payload, "authorization": token}
                )
            ).structured_content

            async def terminal(job):
                for _ in range(100):
                    result = (
                        await client.call_tool("get_run_status", {"job_id": job})
                    ).structured_content
                    if result["status"] not in {"QUEUED", "RUNNING"}:
                        return result
                    await asyncio.sleep(0.05)
                raise AssertionError("mock acquisition did not finish")

            first = await terminal(started["job_id"])
            assert first["status"] == "COMPLETED" and first["model_calls"] == 0
            assert first["items"][0]["identity_verified"] is True
            again = await client.call_tool(
                "acquire_documents", {**payload, "authorization": token}
            )
            assert again.structured_content["error"] == "authorization_missing_or_used"
            resume = {**payload, "resume_job_id": first["job_id"]}
            preview2 = (
                await client.call_tool("acquire_documents", resume)
            ).structured_content
            started2 = (
                await client.call_tool(
                    "acquire_documents", {**resume, "authorization": grant(preview2)}
                )
            ).structured_content
            second = await terminal(started2["job_id"])
            assert second["status"] == "COMPLETED" and second["items"][0]["resumed"]
            assert second["resume_of"] == first["job_id"]
            prepared = await client.call_tool(
                "prepare_documents", {"paths": [second["items"][0]["pdf"]]}
            )
            assert len(prepared.structured_content["documents"]) == 1
            assert marker.read_text("utf-8").splitlines() == [doi]

    asyncio.run(run())
    assert sha256_file(original) == before


@pytest.mark.slow
def test_sdk_title_candidates_and_explicit_selected_doi(tmp_path, monkeypatch, grant):
    papers, workspace = tmp_path / "论文", tmp_path / "结果"
    papers.mkdir()
    pdf = papers / "自编.pdf"
    FIXTURE["_write_pdf"](
        pdf,
        [
            [
                (50, 730, 15, "Self-authored discovery fixture"),
                (50, 680, 12, "10.5555/title-sdk"),
            ]
        ],
        title="Self-authored discovery fixture",
    )
    FIXTURE["_sidecar"](pdf, "10.5555/title-sdk")
    original = sha256_file(pdf)
    metadata_marker, download_marker = (
        tmp_path / "metadata.txt",
        tmp_path / "downloads.txt",
    )
    helper = Path(__file__).parent / "helpers/mcp_title_discovery_server.py"
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)

    async def run():
        async with _acquisition_client(
            papers, workspace, helper, pdf, metadata_marker, download_marker
        ) as client:
            assert "find_paper_candidates" in {
                t.name for t in (await client.list_tools()).tools
            }
            query = {"title_query": "Self-authored discovery fixture", "limit": 2}
            challenge = (
                await client.call_tool("find_paper_candidates", query)
            ).structured_content
            assert (
                challenge["status"] == "AUTHORIZATION_REQUIRED"
                and not metadata_marker.exists()
            )
            token = grant(challenge)
            result = (
                await client.call_tool(
                    "find_paper_candidates", {**query, "authorization": token}
                )
            ).structured_content
            assert result["model_calls"] == result["downloads"] == 0
            assert not download_marker.exists() and len(result["candidates"]) == 2
            assert all(not row["identity_verified"] for row in result["candidates"])
            reused = (
                await client.call_tool(
                    "find_paper_candidates", {**query, "authorization": token}
                )
            ).structured_content
            assert reused["error"] == "authorization_missing_or_used"
            selected = result["candidates"][1]
            payload = {"papers": [{"doi": selected["doi"], "title": selected["title"]}]}
            next_challenge = (
                await client.call_tool("acquire_documents", payload)
            ).structured_content
            assert (
                next_challenge["status"] == "AUTHORIZATION_REQUIRED"
                and not download_marker.exists()
            )
            started = (
                await client.call_tool(
                    "acquire_documents",
                    {**payload, "authorization": grant(next_challenge)},
                )
            ).structured_content
            for _ in range(100):
                status = (
                    await client.call_tool(
                        "get_run_status", {"job_id": started["job_id"]}
                    )
                ).structured_content
                if status["status"] not in {"QUEUED", "RUNNING"}:
                    break
                await asyncio.sleep(0.05)
            assert status["status"] == "COMPLETED"
            assert metadata_marker.read_text("utf-8").splitlines() == [
                query["title_query"]
            ]
            assert download_marker.read_text("utf-8").splitlines() == [
                "10.5555/title-sdk"
            ]

    asyncio.run(run())
    assert sha256_file(pdf) == original
