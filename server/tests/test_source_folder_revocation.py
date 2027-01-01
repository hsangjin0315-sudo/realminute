import asyncio
import json
import os
from unittest.mock import patch

import pytest

from realminute import desktop_cli, source_tools
from realminute_connect import selected_folder
from test_solo_server import MINUTES, Harness, meeting, settled
from test_solo_source_folder import CLAUDE
from test_source_hangul import reader, rendered as rendered
from test_source_index import wait, world as world


def test_date_lookup_discards_conversions_when_the_root_cannot_be_listed(world, rendered):
    (world.folder / "brief.hwp").write_text("oakfrost")
    index = world.make()
    index.connect(world.folder, semantic=False)
    index.round()
    adapter = reader(index)
    assert adapter.search("oakfrost")["hits"]
    with patch.object(selected_folder, "_names", side_effect=PermissionError):
        reply = adapter.find_context_by_date("2026-04-15")
    assert reply == {"documents": [], "warning": "source_unreachable"}
    assert not list((index.folder / "converted").glob("*"))


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions")
@pytest.mark.parametrize("first", ["find_by_date", "open_document"])
def test_first_writer_lookup_after_folder_revocation_clears_all_conversions(tmp_path, rendered, first):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    folder = tmp_path / "docs"
    folder.mkdir()
    day = "2026-04-15"
    for suffix, word in ((".hwp", "oakfrost"), (".hwpx", "ashfrost"), (".md", "birchfrost")):
        (folder / (day + "-brief" + suffix)).write_text(word)
    observations = []

    async def exercise(command, store):
        params = StdioServerParameters(command=command[0], args=command[1:])
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()

            async def call(name, **args):
                reply = await session.call_tool(name, args)
                assert not reply.isError
                return json.loads(reply.content[0].text)

            assert len((await call("find_by_date", date=day))["results"]) == 3
            handle = (await call("search", query="oakfrost"))["results"][0]["handle"]
            assert "oakfrost" in (await call("open_document", handle=handle))["results"][0]["content"]
            folder.chmod(0)
            try:
                args = {"date": day} if first == "find_by_date" else {"handle": handle}
                reply = await call(first, **args)
                observations.append((reply, len(list((store / "converted").glob("*"))), (store / "copy").exists()))
            finally:
                folder.chmod(0o700)

    def check(harness, data, client, backend):
        store = data / "source_search"

        def writer(*args, source=None, **kwargs):
            if source is not None and not observations:
                asyncio.run(exercise(source.with_ticket, store))
            return MINUTES

        assert client.call("POST", "/api/authoring", {"provider": "claude", "consent": True, "auto": False})[0] == 200
        assert client.call("POST", "/api/source-folder", {"dir": str(folder), "semantic": False})[0] == 200
        wait(lambda: len(list((store / "converted").glob("*"))) == 2)
        session = meeting(backend, "claude")
        with patch.object(desktop_cli, "write", writer):
            status, answer = client.call("POST", "/api/meetings/transcribe", {
                "session_id": session.session_id, "dry_run": False, "audience": "internal", "author_choice": CLAUDE,
                "reference_consent": {"decision": "once", "places": ["claude"]},
            })
            assert status == 202, answer
            assert settled(backend, answer["job_id"])["stage"] in ("review_pending", "completed")

    with patch.object(desktop_cli, "unusable_reason", lambda *args: ""):
        Harness(check).run()
    (reply, remaining, copied), = observations
    if first == "find_by_date":
        assert reply == {"status": "ok", "results": [], "warnings": [source_tools.SEARCH_WARNINGS["source_unreachable"]]}
    else:
        assert reply["status"] == "connection_failed" and not reply.get("results")
    assert not copied
    assert remaining == 0
