"""Drive the real server process over stdio against a mock tablet folder."""

import base64
import io
import json
import sys

import anyio
import pytest
from helpers import circle, edit, ids_of
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image

NOTEBOOK = "11111111-1111-4111-8111-111111111111"
LEGACY = "22222222-2222-4222-8222-222222222222"
PAGES = [f"aaaaaaaa-0000-4000-8000-00000000000{i}" for i in range(3)]


@pytest.fixture
def tablet(tmp_path):
    root = tmp_path / "xochitl"
    root.mkdir()

    def doc(uuid, content, **meta):
        base = {"visibleName": "Doc", "type": "DocumentType", "lastModified": "1700000000000"}
        (root / f"{uuid}.metadata").write_text(json.dumps(base | meta))
        (root / f"{uuid}.content").write_text(json.dumps(content))

    pages = [{"id": p} for p in PAGES]
    pages[1]["deleted"] = {"timestamp": "1:2", "value": 1}
    doc(NOTEBOOK, {"fileType": "notebook", "cPages": {"pages": pages}}, visibleName="System Design")
    doc(LEGACY, {"pages": PAGES[:1]}, visibleName="Old notes", lastModified="1600000000000")
    doc("33333333-3333-4333-8333-333333333333", {}, visibleName="Design trash", parent="trash")
    doc("44444444-4444-4444-8444-444444444444", {}, visibleName="Design gone", deleted=True)
    doc("55555555-5555-4555-8555-555555555555", {}, visibleName="Design dir", type="CollectionType")
    return root


def run(tablet, steps):
    async def main():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "rm_design_mcp.server"],
            env={"RM_MOCK_DIR": str(tablet), "PATH": "/usr/bin:/bin"},
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            await steps(session)

    anyio.run(main)


async def call(session, name, **arguments):
    result = await session.call_tool(name, arguments)
    assert not result.is_error, result.content
    return result.content


def test_list_notebooks(tablet):
    async def steps(session):
        assert {t.name for t in (await session.list_tools()).tools} == {
            "list_notebooks", "render_mermaid_to_rm", "pull_design_canvas", "annotate_layer2",
        }  # fmt: skip
        everything = json.loads((await call(session, "list_notebooks"))[0].text)
        assert [(d["name"], d["page_count"]) for d in everything] == [
            ("System Design", 2),
            ("Old notes", 1),
        ]
        found = json.loads((await call(session, "list_notebooks", filter="dESIGN"))[0].text)
        assert [d["uuid"] for d in found] == [NOTEBOOK]

    run(tablet, steps)


def test_full_loop(tablet, tmp_path, sample):
    repo = tmp_path / "my repo"
    repo.mkdir()
    where = {"notebook_uuid": NOTEBOOK, "page_index": 1}  # skips the deleted page
    page_file = tablet / NOTEBOOK / f"{PAGES[2]}.rm"

    async def steps(session):
        push = {**where, "repo_path": str(repo), "mermaid_code": sample}
        summary = json.loads((await call(session, "render_mermaid_to_rm", **push))[0].text)
        assert summary["node_count"] == 4 and summary["page_uuid"] == PAGES[2]
        assert (repo / ".rm-sync" / "preview_1.png").is_file()
        config = json.loads((repo / ".rm-sync" / "config.json").read_text())
        assert config == {"notebook_uuid": NOTEBOOK, "notebook_name": "System Design"}

        # Pushing again over our own untouched diagram is fine.
        await call(session, "render_mermaid_to_rm", **push)

        layout = json.loads((repo / ".rm-sync" / "layout_1.json").read_text())
        client = next(n["bbox"] for n in layout["nodes"] if n["id"] == "client")
        page_file.write_bytes(
            edit(
                page_file.read_bytes(),
                move=(ids_of(layout, "worker"), (-60, 40)),
                add=[circle(client)],
            )
        )
        edited = page_file.read_bytes()

        refused = await session.call_tool("render_mermaid_to_rm", push)
        assert refused.is_error and "overwrite=True" in refused.content[0].text
        assert page_file.read_bytes() == edited

        image, text = await call(session, "pull_design_canvas", **where, repo_path=str(repo))
        assert Image.open(io.BytesIO(base64.b64decode(image.data))).format == "PNG"
        diff = json.loads(text.text)
        assert [(n["id"], n["change"]) for n in diff["modified_or_deleted_nodes"]] == [
            ("worker", "moved")
        ]
        assert diff["new_strokes_near"]["client"]["kinds"] == {"circled": 1}
        x, y, *_ = diff["open_whitespace_regions"][0]

        note = {"type": "callout", "x": x, "y": y, "text": "Retries?", "arrow_to": [0, 700]}
        done = await call(session, "annotate_layer2", **where, annotations=[note])
        assert "Wrote 1 annotation" in done[0].text
        _, text = await call(session, "pull_design_canvas", **where, repo_path=str(repo))
        assert json.loads(text.text)["new_strokes_near"] == diff["new_strokes_near"]

        await call(session, "render_mermaid_to_rm", **push, overwrite=True)
        backups = (repo / ".rm-sync" / "backups").glob("*.rm")
        assert any(len(b.read_bytes()) > len(edited) for b in backups)

    run(tablet, steps)


def test_new_page_is_appended(tablet, tmp_path, sample):
    before = json.loads((tablet / f"{NOTEBOOK}.content").read_text())

    async def steps(session):
        push = {"notebook_uuid": NOTEBOOK, "repo_path": str(tmp_path), "mermaid_code": sample}
        for expected in (2, 3):
            result = await call(session, "render_mermaid_to_rm", **push, new_page=True)
            summary = json.loads(result[0].text)
            assert summary["page_index"] == expected
            assert (tablet / NOTEBOOK / f"{summary['page_uuid']}.rm").is_file()
        _, text = await call(
            session, "pull_design_canvas", notebook_uuid=NOTEBOOK, repo_path=str(tmp_path), page_index=3
        )
        diff = json.loads(text.text)
        assert diff["has_layout"] and not diff["modified_or_deleted_nodes"]

    run(tablet, steps)
    after = json.loads((tablet / f"{NOTEBOOK}.content").read_text())
    assert after["cPages"]["pages"][:3] == before["cPages"]["pages"]
    assert after["pageCount"] == 4
    keys = [p["idx"]["value"] for p in after["cPages"]["pages"][3:]]
    assert keys == sorted(set(keys))
    assert json.loads((tablet / f"{NOTEBOOK}.metadata").read_text())["visibleName"] == "System Design"


def test_errors_are_readable(tablet, tmp_path):
    good = {"repo_path": str(tmp_path), "notebook_uuid": NOTEBOOK}

    async def steps(session):
        for name, arguments, expected in [
            ("pull_design_canvas", good | {"page_index": 7}, "out of range"),
            ("pull_design_canvas", good | {"notebook_uuid": "../../etc"}, "Not a notebook UUID"),
            ("pull_design_canvas", good | {"repo_path": "/no/such"}, "existing folder"),
            ("render_mermaid_to_rm", good | {"mermaid_code": "pie\n"}, "flowchart"),
        ]:
            result = await session.call_tool(name, arguments)
            assert result.is_error and expected in result.content[0].text

    run(tablet, steps)
