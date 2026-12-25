"""Build v6 .rm pages: the Layer 1 diagram and the Layer 2 AI annotations.

Annotating splices raw blocks instead of re-serialising the page. rmscene does
not round-trip everything (stroke timestamps, for example), so every block
that is not ours is copied through byte for byte.
"""

from __future__ import annotations

import dataclasses
import io
import math
import struct
from collections.abc import Iterable, Iterator
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from rmscene import CrdtId, LwwValue, read_blocks, write_blocks
from rmscene import scene_items as si
from rmscene.crdt_sequence import CrdtSequenceItem
from rmscene.scene_stream import (
    AuthorIdsBlock,
    Block,
    MigrationInfoBlock,
    PageInfoBlock,
    SceneGroupItemBlock,
    SceneInfo,
    SceneLineItemBlock,
    SceneTreeBlock,
    TreeNodeBlock,
)
from rmscene.tagged_block_common import HEADER_V6

from . import strokes
from .mermaid_layout import Diagram
from .strokes import Polyline

AI_LAYER = "AI_Layer"
PAGE_X = (-702.0, 702.0)
PAGE_Y = (0.0, 1872.0)

_ROOT = CrdtId(0, 1)
_LAYER1 = CrdtId(0, 11)
_LAYER1_ITEM = CrdtId(0, 13)
_NONE = CrdtId(0, 0)
_AUTHOR = UUID("6f1c2d3e-0b5a-4c1e-9a57-7d3f0a9c4e21")

_CALLOUT_FONT = 22.0
_LABEL_WRAP = 340.0
_CALLOUT_PAD = 14.0


class Callout(BaseModel):
    """A dashed note whose top-left corner is (x, y), optionally pointing somewhere."""

    model_config = ConfigDict(extra="forbid")
    type: Literal["callout"]
    x: float
    y: float
    text: str = Field(min_length=1)
    arrow_to: tuple[float, float] | None = None
    width: float = Field(default=340.0, ge=100, le=1300)  # where the text wraps


class DashedBox(BaseModel):
    """A dashed rectangle with its top-left corner at (x, y)."""

    model_config = ConfigDict(extra="forbid")
    type: Literal["dashed_box"]
    x: float
    y: float
    w: float = Field(gt=0)
    h: float = Field(gt=0)
    label: str = ""


Annotation = Annotated[Callout | DashedBox, Field(discriminator="type")]


# --------------------------------------------------------------------------
# Strokes


def make_line(
    points: Polyline, annotation: bool = False, gray: bool = False, thickness: float = 2.0
) -> si.Line:
    thickness = 1.0 if annotation else thickness
    width, pressure = (7, 120) if annotation else (round(5 * thickness), 170)
    return si.Line(
        color=si.PenColor.GRAY if annotation or gray else si.PenColor.BLACK,
        tool=si.Pen.FINELINER_2,
        points=[
            si.Point(round(x, 2), round(y, 2), speed=0, direction=0, width=width, pressure=pressure)
            for x, y in points
        ],
        thickness_scale=thickness,
        starting_length=0.0,
    )


def is_generated(line: si.Line) -> bool:
    """Whether this tool drew the stroke. A hand never has constant zero speed and tilt."""
    if line.tool != si.Pen.FINELINER_2 or len(line.points) < 2:
        return False
    first = line.points[0]
    return first.pressure in (120, 170) and all(
        p.speed == 0
        and p.direction == 0
        and p.width == first.width
        and p.pressure == first.pressure
        for p in line.points
    )


def _line_blocks(
    parent: CrdtId, lines: Iterable[si.Line], first_id: int, left: CrdtId = _NONE
) -> Iterator[SceneLineItemBlock]:
    for offset, line in enumerate(lines):
        item_id = CrdtId(1, first_id + offset)
        yield SceneLineItemBlock(parent, CrdtSequenceItem(item_id, left, _NONE, 0, line))
        left = item_id


def _to_bytes(blocks: Iterable[Block]) -> bytes:
    out = io.BytesIO()
    write_blocks(out, blocks)
    return out.getvalue()


# --------------------------------------------------------------------------
# Layer 1: diagram


def _scene_info(page: bytes | None) -> bytes:
    """The page's own settings block (paper size and so on), if it can be reused as is."""
    if page is not None:
        for raw, block in zip(_raw_blocks(page), read_blocks(io.BytesIO(page))):
            if isinstance(block, SceneInfo) and block.current_layer.value in (_NONE, _LAYER1):
                return raw
    return b""


def _page(lines: list[si.Line], replacing: bytes | None = None) -> tuple[bytes, list[CrdtId]]:
    line_blocks = list(_line_blocks(_LAYER1, lines, first_id=20))
    header = _to_bytes(
        [
            AuthorIdsBlock({1: _AUTHOR}),
            MigrationInfoBlock(CrdtId(1, 1), is_device=True),
            PageInfoBlock(1, 0, 0, 0),
        ]
    )
    body = _to_bytes(
        [
            SceneTreeBlock(_LAYER1, _NONE, True, _ROOT),
            TreeNodeBlock(si.Group(_ROOT)),
            TreeNodeBlock(si.Group(_LAYER1, label=LwwValue(CrdtId(0, 12), "Layer 1"))),
            SceneGroupItemBlock(_ROOT, CrdtSequenceItem(_LAYER1_ITEM, _NONE, _NONE, 0, _LAYER1)),
            *line_blocks,
        ]
    )
    data = header + _scene_info(replacing) + body[len(HEADER_V6) :]
    return data, [block.item.item_id for block in line_blocks]


def _bbox(polylines: list[Polyline]) -> list[float]:
    xs = [x for line in polylines for x, _ in line]
    ys = [y for line in polylines for _, y in line]
    return [round(v, 1) for v in (min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))]


def build_diagram_page(
    diagram: Diagram, replacing: bytes | None = None
) -> tuple[bytes, dict[str, Any]]:
    """Return the .rm bytes and the layout record that later diffs compare against.

    `replacing` is the page's current content, whose paper settings are kept.
    """
    parts: list[tuple[dict[str, Any], list[Polyline]]] = []
    for node in diagram.nodes.values():
        drawn = strokes.node_outline(node.shape, node.x, node.y, node.w, node.h)
        center_y = node.y + node.h / 2 + (
            node.h * strokes.DB_ELLIPSE / 2 if node.shape == "db" else 0
        )
        drawn += strokes.text_strokes(
            node.text, node.x + node.w / 2, center_y, diagram.font_size, center=True
        )
        record = {"kind": "node", "id": node.id, "label": node.label, "shape": node.shape}
        parts.append((record, drawn))
    for edge in diagram.edges:
        path = strokes.densify(edge.points)
        drawn = strokes.dash(path) if edge.dashed else [path]
        if edge.arrow:
            drawn.append(strokes.arrowhead(edge.points, diagram.edge_font_size * 0.8))
        if edge.both:
            drawn.append(strokes.arrowhead(edge.points[::-1], diagram.edge_font_size * 0.8))
        if edge.text and edge.label_center:
            drawn += strokes.text_strokes(
                edge.text, *edge.label_center, diagram.edge_font_size, center=True
            )
        record = {"kind": "edge", "src": edge.src, "dst": edge.dst, "label": edge.label}
        parts.append((record, drawn))

    for group in diagram.groups.values():
        drawn = [strokes.densify(strokes.rect(group.x, group.y, group.w, group.h))]
        if group.label and group.label_center:
            drawn += strokes.text_strokes(
                group.label, *group.label_center, diagram.edge_font_size, center=True
            )
        parts.append(({"kind": "group", "id": group.id, "label": group.label}, drawn))

    # Small text turns into blobs unless the pen gets finer with it.
    thickness = round(_clamp(diagram.font_size / 15, 1.0, 2.0), 2)
    lines = [
        make_line(polyline, gray=record["kind"] == "group" and i == 0, thickness=thickness)
        for record, drawn in parts
        for i, polyline in enumerate(drawn)
    ]
    data, ids = _page(lines, replacing)

    found: dict[str, list] = {"node": [], "edge": [], "group": []}
    cursor = 0
    for record, drawn in parts:
        record["bbox"] = _bbox(drawn)
        record["strokes"] = [
            {
                "id": [ids[i].part1, ids[i].part2],
                "points": [[p.x, p.y] for p in lines[i].points],
            }
            for i in range(cursor, cursor + len(drawn))
        ]
        cursor += len(drawn)
        found[record.pop("kind")].append(record)
    return data, {
        "version": 1,
        "nodes": found["node"],
        "edges": found["edge"],
        "groups": found["group"],
    }


# --------------------------------------------------------------------------
# Layer 2: annotations


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(value, max(low, high)))


def _callout(note: Callout) -> list[Polyline]:
    text = strokes.wrap_text(note.text, _CALLOUT_FONT, note.width)
    tw, th = strokes.text_size(text, _CALLOUT_FONT)
    # Leave room for descenders below the last baseline.
    w, h = tw + 2 * _CALLOUT_PAD, th + 2 * _CALLOUT_PAD + _CALLOUT_FONT * 0.3
    x = _clamp(note.x, PAGE_X[0] + 10, PAGE_X[1] - 10 - w)
    y = _clamp(note.y, PAGE_Y[0] + 10, PAGE_Y[1] - 10 - h)
    out = strokes.dash(strokes.rect(x, y, w, h))
    out += strokes.text_strokes(text, x + _CALLOUT_PAD, y + _CALLOUT_PAD, _CALLOUT_FONT)
    if note.arrow_to:
        tx = _clamp(note.arrow_to[0], *PAGE_X)
        ty = _clamp(note.arrow_to[1], *PAGE_Y)
        start = (_clamp(tx, x, x + w), _clamp(ty, y, y + h))
        if math.hypot(tx - start[0], ty - start[1]) > 5:
            out += strokes.dash([start, (tx, ty)])
            out.append(strokes.arrowhead([start, (tx, ty)], 18))
    return out


def _dashed_box(box: DashedBox) -> list[Polyline]:
    x0, x1 = _clamp(box.x, *PAGE_X), _clamp(box.x + box.w, *PAGE_X)
    y0, y1 = _clamp(box.y, *PAGE_Y), _clamp(box.y + box.h, *PAGE_Y)
    if x1 - x0 < 1 or y1 - y0 < 1:
        raise ValueError(f"dashed_box at ({box.x}, {box.y}) lies outside the page")
    out = strokes.dash(strokes.rect(x0, y0, x1 - x0, y1 - y0))
    if box.label:
        text = strokes.wrap_text(box.label, _CALLOUT_FONT, max(x1 - x0, _LABEL_WRAP))
        tw, th = strokes.text_size(text, _CALLOUT_FONT)
        above = y0 - th - 14
        top = above if above >= PAGE_Y[0] + 5 else y0 + 12
        out += strokes.text_strokes(text, _clamp(x0, PAGE_X[0] + 5, PAGE_X[1] - 5 - tw), top, _CALLOUT_FONT)
    return out


def _raw_blocks(page: bytes) -> list[bytes]:
    """Split a page into its framed blocks: u32 length, 4 header bytes, body."""
    if not page.startswith(HEADER_V6):
        raise ValueError("Not a v6 .rm page. Open and edit it on current firmware first.")
    out, pos = [], len(HEADER_V6)
    while pos < len(page):
        end = pos + 8 + struct.unpack_from("<I", page, pos)[0]
        if end > len(page):
            raise ValueError("The .rm page is truncated")
        out.append(page[pos:end])
        pos = end
    return out


def _max_id(value: Any) -> int:
    if isinstance(value, CrdtId):
        return value.part2 if value.part2 < 1 << 40 else 0  # skip the special anchor ids
    if isinstance(value, si.Line):
        return _max_id(value.move_id)
    if dataclasses.is_dataclass(value):
        return max((_max_id(getattr(value, f.name)) for f in dataclasses.fields(value)), default=0)
    if isinstance(value, dict):
        return max((_max_id(v) for pair in value.items() for v in pair), default=0)
    if hasattr(value, "sequence_items"):
        return max(
            (
                _max_id(item) + (len(item.value) if isinstance(item.value, str) else 0)
                for item in value.sequence_items()
            ),
            default=0,
        )
    return 0


def live_group_items(blocks: list[Block]) -> list[SceneGroupItemBlock]:
    """The group entries that still count, in file order.

    Moving a group adds a second entry under its new parent, and deleting one
    may leave its entry behind. What really happened is in the SceneTreeBlocks:
    the newest one for a group names its parent, or has is_update unset if the
    group was deleted.
    """
    parents: dict[CrdtId, tuple[CrdtId, CrdtId | None]] = {}
    for b in blocks:
        if isinstance(b, SceneTreeBlock):
            node = b.tree_id if b.node_id == _NONE else b.node_id
            if node not in parents or _newer(b.tree_id, parents[node][0]):
                parents[node] = (b.tree_id, b.parent_id if b.is_update else None)
    newest: dict[CrdtId, SceneGroupItemBlock] = {}
    for b in blocks:
        if isinstance(b, SceneGroupItemBlock) and b.item.value in parents:
            node = b.item.value
            if parents[node][1] == b.parent_id and (
                node not in newest or _newer(b.item.item_id, newest[node].item.item_id)
            ):
                newest[node] = b
    keep = {id(b) for b in newest.values()}
    return [b for b in blocks if id(b) in keep]


def _newer(a: CrdtId, b: CrdtId) -> bool:
    return (a.part2, a.part1) > (b.part2, b.part1)


def annotate_page(
    page: bytes | None, annotations: list[Callout | DashedBox], clear_existing: bool = True
) -> bytes:
    """Draw annotations on the AI layer, leaving every other block untouched.

    Clearing removes only strokes this tool drew, so handwriting the user added
    to the AI layer survives.
    """
    lines = [
        make_line(polyline, annotation=True)
        for note in annotations
        for polyline in (_callout(note) if isinstance(note, Callout) else _dashed_box(note))
    ]
    if page is None:
        page, _ = _page([])
    raw = _raw_blocks(page)
    parsed = list(read_blocks(io.BytesIO(page)))
    if len(raw) != len(parsed):
        raise ValueError("Could not match the page's blocks; refusing to modify it")

    layers = [b.item for b in live_group_items(parsed) if b.parent_id == _ROOT]
    live = {item.value for item in layers}
    ai_node = next(
        (
            b.group.node_id for b in parsed
            if isinstance(b, TreeNodeBlock)
            and b.group.label.value == AI_LAYER
            and b.group.node_id in live
        ),
        None,
    )  # fmt: skip

    next_id = max((_max_id(b) for b in parsed), default=0) + 1000
    kept: list[tuple[bytes, Block]] = []
    left = _NONE
    for data, block in zip(raw, parsed):
        if ai_node and isinstance(block, SceneLineItemBlock) and block.parent_id == ai_node:
            if clear_existing and block.item.value is not None and is_generated(block.item.value):
                continue
            left = block.item.item_id
        kept.append((data, block))

    new_layer: list[Block] = []
    if ai_node is None:
        ai_node = CrdtId(0, next_id)
        new_layer = [
            SceneTreeBlock(ai_node, _NONE, True, _ROOT),
            TreeNodeBlock(si.Group(ai_node, label=LwwValue(CrdtId(0, next_id + 1), AI_LAYER))),
            SceneGroupItemBlock(
                _ROOT,
                CrdtSequenceItem(
                    CrdtId(0, next_id + 2),
                    layers[-1].item_id if layers else _NONE,
                    _NONE,
                    0,
                    ai_node,
                ),
            ),
        ]
        next_id += 3

    # Real pages group blocks by type, so each new one goes after the last of its kind,
    # but never ahead of the new block it depends on.
    out = [data for data, _ in kept]
    at = 0
    for block in new_layer:
        same = [i for i, (_, b) in enumerate(kept) if type(b) is type(block)]
        at = max(at, same[-1] if same else len(kept) - 1)
        out[at] += _to_bytes([block])[len(HEADER_V6) :]
    body = _to_bytes(_line_blocks(ai_node, lines, next_id, left))[len(HEADER_V6) :]
    return HEADER_V6 + b"".join(out) + body
