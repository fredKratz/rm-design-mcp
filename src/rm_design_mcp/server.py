"""MCP server exposing the four reMarkable design tools over stdio."""

from __future__ import annotations

import functools
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import ssh_sync
from .mermaid_layout import layout_mermaid
from .rm_reader import has_unsaved_edits, load_page, open_whitespace, render_png, spatial_diff
from .rm_writer import Annotation, annotate_page, build_diagram_page

REFRESH_HINT = (
    "On the tablet, swipe to another page and back to see the change. Keep a different page open "
    "while pushing: the tablet may save an open page over the new one."
)
COORDINATES = (
    "All coordinates are page units: x runs from -702 (left) to 702 (right) with 0 in the centre, "
    "y runs from 0 (top) to 1872 (bottom). Boxes are [x, y, w, h] from their top-left corner."
)

mcp = MCPServer(
    "rm-design",
    instructions=(
        "Collaborate on system design diagrams with a reMarkable tablet. Typical loop: "
        "list_notebooks, render_mermaid_to_rm to push docs/system.md, let the user edit by hand, "
        "pull_design_canvas to see and diff the edits, update docs/system.md, and "
        "annotate_layer2 to leave critique without touching the user's ink. " + COORDINATES
    ),
)


def _tool(fn):
    """Register a tool whose expected failures reach the agent as readable messages."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (ssh_sync.TabletError, ValueError, OSError) as exc:
            raise ToolError(str(exc)) from exc

    # Results are plain content blocks; images cannot be sent as structured output.
    return mcp.tool(structured_output=False)(wrapper)


def _sync_dir(repo_path: str) -> Path:
    repo = Path(repo_path).expanduser()
    if not repo.is_absolute() or not repo.is_dir():
        raise ValueError(f"repo_path must be the absolute path of an existing folder: {repo_path}")
    folder = repo / ".rm-sync"
    folder.mkdir(exist_ok=True)
    return folder


def _load_layout(folder: Path, page_index: int, page_uuid: str) -> dict[str, Any] | None:
    try:
        layout = json.loads((folder / f"layout_{page_index}.json").read_text())
    except FileNotFoundError:
        return None
    # Pages can be reordered, or the repo bound to another notebook, since the push.
    return layout if layout.get("page_uuid") == page_uuid else None


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


@_tool
def list_notebooks(filter: str | None = None) -> str:
    """List notebooks on the tablet as JSON, most recently modified first.

    filter: optional case-insensitive text to look for in the name.
    """
    with ssh_sync.open_store() as store:
        return _json(ssh_sync.list_documents(store, filter))


@_tool
def render_mermaid_to_rm(
    mermaid_code: str,
    notebook_uuid: str,
    repo_path: str,
    page_index: int = 0,
    overwrite: bool = False,
    new_page: bool = False,
    restart_ui: bool = False,
) -> str:
    """Draw a Mermaid flowchart on a notebook page as native, editable pen strokes.

    This REPLACES the whole page. If the page has handwriting or edits, the call is refused
    unless overwrite=True; call pull_design_canvas first so nothing is lost. The old page is
    always backed up under <repo_path>/.rm-sync/backups.

    mermaid_code: a flowchart, or Markdown containing a ```mermaid block. Supports TD/LR/BT/RL,
        [box], (rounded), ([stadium]), [(database)], {decision}, subgraph frames, and -->,
        -->|label|, <-->, ---, -.->.
    repo_path: absolute path of the repo that owns the diagram; sync state goes in .rm-sync/.
    page_index: 0-based page number.
    new_page: add a page at the end of the notebook instead of using page_index. This restarts the
        tablet UI, so do it sparingly.
    restart_ui: restart the tablet UI to show the change at once (takes a few seconds).
    """
    folder = _sync_dir(repo_path)
    diagram = layout_mermaid(mermaid_code)
    with ssh_sync.open_store() as store:
        page_uuid, name = ssh_sync.resolve_page(
            store, notebook_uuid, 0 if new_page else page_index
        )
        path = ssh_sync.page_path(notebook_uuid, page_uuid)
        old = None if new_page else store.read(path)
        backup = None
        if old is not None:
            if not overwrite and has_unsaved_edits(
                load_page(old), _load_layout(folder, page_index, page_uuid)
            ):
                raise ValueError(
                    f"Page {page_index} of {name!r} has handwriting or edits that this would "
                    "replace. Nothing was changed. Review it with pull_design_canvas, then pass "
                    "overwrite=True or choose an empty page."
                )
            backup = folder / "backups" / f"{page_uuid}-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.rm"
            backup.parent.mkdir(exist_ok=True)
            backup.write_bytes(old)
        data, layout = build_diagram_page(diagram, replacing=old)
        png = render_png(load_page(data))[0]
        if new_page:
            with store.ui_stopped():
                [(page_index, page_uuid)] = ssh_sync.append_pages(store, notebook_uuid, [data])
        else:
            store.write(path, data)
        preview = folder / f"preview_{page_index}.png"
        preview.write_bytes(png)
        layout |= {"notebook_uuid": notebook_uuid, "page_uuid": page_uuid}
        (folder / f"layout_{page_index}.json").write_text(json.dumps(layout))
        (folder / "config.json").write_text(
            json.dumps({"notebook_uuid": notebook_uuid, "notebook_name": name}, indent=2) + "\n"
        )
        if restart_ui and not new_page:
            store.restart_ui()
    return _json(
        {
            "page_index": page_index,
            "node_count": len(layout["nodes"]),
            "edge_count": len(layout["edges"]),
            "notebook_name": name,
            "page_uuid": page_uuid,
            "preview_png": str(preview),
            "backup": str(backup) if backup else None,
            "warnings": diagram.warnings,
            "next_step": "The tablet UI was restarted."
            if restart_ui or new_page
            else REFRESH_HINT,
        }
    )


@_tool
def pull_design_canvas(notebook_uuid: str, repo_path: str, page_index: int = 0) -> list[Any]:
    """Fetch a page as an image, plus a JSON diff against the last pushed diagram.

    The diff reports nodes that were moved, deleted or partially erased, nodes with new ink
    around them (circled, drawn_over, nearby), other new ink, and the largest free areas for
    annotations. Read handwriting from the image; the diff only says where to look.

    Units: x -702..702 (0 is the centre), y 0..1872 downwards, boxes [x, y, w, h].
    """
    folder = _sync_dir(repo_path)
    with ssh_sync.open_store() as store:
        page_uuid, name = ssh_sync.resolve_page(store, notebook_uuid, page_index)
        data = store.read(ssh_sync.page_path(notebook_uuid, page_uuid))
    page = load_page(data)
    png, image_info = render_png(page)
    diff = spatial_diff(page, _load_layout(folder, page_index, page_uuid))
    diff["open_whitespace_regions"] = open_whitespace(page, [n["bbox"] for n in diff["nodes"]])
    if not diff["has_layout"]:
        diff["note"] = "No diagram was pushed to this page from this repo, so all ink counts as new."
    if page.unreadable_blocks:
        diff["warning"] = "Some content could not be read and is missing from the image."
    summary = {
        "notebook_name": name,
        "page_uuid": page_uuid,
        "coordinates": COORDINATES,
        "image": image_info
        | {"mapping": "page_x = pixel_x / pixels_per_unit + origin_x (same for y)"},
        **diff,
    }
    return [Image(data=png, format="png"), _json(summary)]


@_tool
def annotate_layer2(
    notebook_uuid: str,
    annotations: list[Annotation],
    page_index: int = 0,
    clear_existing: bool = True,
    restart_ui: bool = False,
) -> str:
    """Write gray dashed notes on a separate AI layer. The user's own layers are never changed.

    Pull the page first and place notes inside open_whitespace_regions. Callout text wraps at
    340 units wide unless "width" says otherwise. Units: x -702..702 (0 is the centre), y 0..1872 downwards.

    annotations: items like
        {"type": "callout", "x": 250, "y": 300, "text": "...", "arrow_to": [100, 700]}
        {"type": "dashed_box", "x": -300, "y": 900, "w": 400, "h": 200, "label": "..."}
    clear_existing: replace earlier AI notes (default) or add to them. An empty list clears them.
    """
    with ssh_sync.open_store() as store:
        page_uuid, name = ssh_sync.resolve_page(store, notebook_uuid, page_index)
        path = ssh_sync.page_path(notebook_uuid, page_uuid)
        store.write(path, annotate_page(store.read(path), annotations, clear_existing))
        if restart_ui:
            store.restart_ui()
    hint = "The tablet UI was restarted." if restart_ui else REFRESH_HINT
    return f"Wrote {len(annotations)} annotation(s) to page {page_index} of {name!r}. {hint}"


def main() -> None:
    # Newer firmware adds fields rmscene does not know, which it reports for every block.
    logging.getLogger("rmscene").setLevel(logging.ERROR)
    mcp.run()


if __name__ == "__main__":
    main()
