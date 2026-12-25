"""Edit pages the way someone holding the tablet would."""

import io
import math

from rmscene import CrdtId, read_blocks, write_blocks
from rmscene import scene_items as si
from rmscene.crdt_sequence import CrdtSequenceItem
from rmscene.scene_stream import SceneLineItemBlock

LAYER1 = CrdtId(0, 11)


def edit(page: bytes, keep=lambda item: True, move=None, add=(), layer=LAYER1) -> bytes:
    """Drop strokes failing `keep`, shift those in `move`, and add handwriting."""
    ids, (dx, dy) = move or ((), (0, 0))
    out, fresh = [], 90000
    for block in read_blocks(io.BytesIO(page)):
        if isinstance(block, SceneLineItemBlock):
            item_id = (block.item.item_id.part1, block.item.item_id.part2)
            if not keep(item_id):
                continue
            if item_id in ids:  # the tablet may re-create moved strokes under new ids
                for p in block.item.value.points:
                    p.x, p.y = p.x + dx, p.y + dy
                block.item.item_id = CrdtId(2, fresh)
                fresh += 1
        out.append(block)
    for points in add:
        line = si.Line(
            si.PenColor.BLACK,
            si.Pen.BALLPOINT_2,
            [si.Point(x, y, 12 + i % 5, 40, 9 + i % 3, 90 + i % 20) for i, (x, y) in enumerate(points)],
            2.0,
            0.0,
        )
        item = CrdtSequenceItem(CrdtId(2, fresh), CrdtId(0, 0), CrdtId(0, 0), 0, line)
        out.append(SceneLineItemBlock(layer, item))
        fresh += 1
    data = io.BytesIO()
    write_blocks(data, out)
    return data.getvalue()


def ids_of(layout, node_id):
    node = next(n for n in layout["nodes"] if n["id"] == node_id)
    return {tuple(s["id"]) for s in node["strokes"]}


def circle(box, grow=1.5):
    x, y, w, h = box
    cx, cy = x + w / 2, y + h / 2
    return [
        (cx + w / 2 * grow * math.cos(i / 20 * math.tau), cy + h / 2 * grow * math.sin(i / 20 * math.tau))
        for i in range(20)
    ]
