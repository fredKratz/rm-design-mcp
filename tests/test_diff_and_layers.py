import io

import pytest
from helpers import circle, edit, ids_of
from pydantic import TypeAdapter, ValidationError
from rmscene import CrdtId, LwwValue, read_blocks
from rmscene import scene_items as si
from rmscene.crdt_sequence import CrdtSequenceItem
from rmscene.scene_stream import (
    SceneGroupItemBlock,
    SceneInfo,
    SceneLineItemBlock,
    SceneTreeBlock,
    TreeNodeBlock,
)

from rm_design_mcp import rm_writer as w
from rm_design_mcp.rm_reader import has_unsaved_edits, load_page, open_whitespace, spatial_diff

NOTES = [
    w.Callout(type="callout", x=250, y=300, text="What if the queue is down?", arrow_to=(100, 700)),
    w.DashedBox(type="dashed_box", x=-300, y=900, w=400, h=200, label="Single point of failure"),
]


def diff(page, layout):
    return spatial_diff(load_page(page), layout)


def box_of(layout, node_id):
    return next(n["bbox"] for n in layout["nodes"] if n["id"] == node_id)


def ai_node(page):
    return next(
        b.group.node_id for b in read_blocks(io.BytesIO(page))
        if isinstance(b, TreeNodeBlock) and b.group.label.value == w.AI_LAYER
    )  # fmt: skip


def test_untouched_page_has_no_changes(pushed):
    d = diff(*pushed)
    assert not d["modified_or_deleted_nodes"] and not d["modified_or_deleted_edges"]
    assert not d["new_strokes_near"] and not d["other_new_ink"]
    assert not has_unsaved_edits(load_page(pushed[0]), pushed[1])


def test_moved_node(pushed):
    page, layout = pushed
    moved = edit(page, move=(ids_of(layout, "worker"), (-90.25, 210.5)))
    d = diff(moved, layout)
    (change,) = d["modified_or_deleted_nodes"]
    assert (change["id"], change["change"]) == ("worker", "moved")
    assert change["moved_by"] == pytest.approx([-90.2, 210.5], abs=0.2)
    assert not d["modified_or_deleted_edges"] and not d["other_new_ink"]
    assert has_unsaved_edits(load_page(moved), layout)


def test_moving_one_of_two_identical_nodes():
    from rm_design_mcp.mermaid_layout import layout_mermaid

    page, layout = w.build_diagram_page(layout_mermaid("flowchart LR\nA[Cache] --> B[Cache]"))
    d = diff(edit(page, move=(ids_of(layout, "B"), (0, 300))), layout)
    (change,) = d["modified_or_deleted_nodes"]
    assert (change["id"], change["moved_by"]) == ("B", [0, 300])


def test_deleted_and_partially_erased_nodes(pushed):
    page, layout = pushed
    gone = ids_of(layout, "db")
    half = set(sorted(ids_of(layout, "client"))[::2])
    d = diff(edit(page, keep=lambda i: i not in gone | half), layout)
    assert {c["id"]: c["change"] for c in d["modified_or_deleted_nodes"]} == {
        "db": "deleted",
        "client": "partially_erased",
    }


def test_circle_note_and_loose_ink(pushed):
    page, layout = pushed
    x, y, width, height = box_of(layout, "db")
    note = [(x + width + 20 + i, y + 5 * (i % 3)) for i in range(20)]
    loose = [(-650 + i, 60) for i in range(20)]
    d = diff(edit(page, add=[circle(box_of(layout, "client")), note, loose]), layout)
    assert d["new_strokes_near"]["client"]["kinds"] == {"circled": 1}
    assert d["new_strokes_near"]["db"]["kinds"] == {"nearby": 1}
    assert [c["stroke_count"] for c in d["other_new_ink"]] == [1]


def test_layer2_leaves_every_existing_block_byte_identical(pushed):
    page = edit(pushed[0], add=[circle(box_of(pushed[1], "api"))])
    after = w.annotate_page(page, NOTES)
    before_blocks, after_blocks = w._raw_blocks(page), w._raw_blocks(after)
    remaining = iter(after_blocks)
    assert all(block in remaining for block in before_blocks)  # same bytes, same order

    def layer1(data):
        return [(s.id, s.points) for s in load_page(data).strokes if not s.ai_layer]

    assert layer1(page) == layer1(after)
    assert any(s.ai_layer for s in load_page(after).strokes)
    assert diff(after, pushed[1]) == diff(page, pushed[1])


def test_replacing_and_appending_annotations(pushed):
    def count(data):
        return sum(s.ai_layer for s in load_page(data).strokes)

    once = w.annotate_page(pushed[0], NOTES)
    assert count(w.annotate_page(once, NOTES)) == count(once)
    assert count(w.annotate_page(once, NOTES, clear_existing=False)) == 2 * count(once)
    assert count(w.annotate_page(once, [])) == 0
    labels = [
        b.group.label.value for b in read_blocks(io.BytesIO(w.annotate_page(once, NOTES)))
        if isinstance(b, TreeNodeBlock)
    ]  # fmt: skip
    assert labels.count(w.AI_LAYER) == 1


def test_clearing_keeps_handwriting_on_the_ai_layer(pushed):
    page = w.annotate_page(pushed[0], NOTES)
    page = edit(page, add=[[(0, 1800), (20, 1810), (40, 1800)]], layer=ai_node(page))
    left = [s for s in load_page(w.annotate_page(page, [])).strokes if s.ai_layer]
    assert [s.id for s in left] == [CrdtId(2, 90000)]


def test_new_ids_are_unique(pushed):
    page = w.annotate_page(w.annotate_page(pushed[0], NOTES), NOTES, clear_existing=False)
    ids = [
        b.item.item_id for b in read_blocks(io.BytesIO(page)) if isinstance(b, SceneLineItemBlock)
    ]
    assert len(ids) == len(set(ids))


def test_annotating_a_page_with_no_file():
    strokes = load_page(w.annotate_page(None, NOTES)).strokes
    assert strokes and all(s.ai_layer for s in strokes)


def test_annotations_stay_on_the_page():
    notes = [w.Callout(type="callout", x=900, y=5000, text="far away " * 20, arrow_to=(-9999, 0))]
    for s in load_page(w.annotate_page(None, notes)).strokes:
        assert all(-702 <= x <= 702 and 0 <= y <= 1872 for x, y in s.points)


def test_annotation_schema_rejects_unknown_shapes():
    adapter = TypeAdapter(list[w.Annotation])
    with pytest.raises(ValidationError):
        adapter.validate_python([{"type": "arrow", "x": 1, "y": 2}])
    with pytest.raises(ValidationError):
        adapter.validate_python([{"type": "dashed_box", "x": 1, "y": 2, "w": 0, "h": 3}])


def test_whitespace_is_empty_and_disjoint(pushed):
    page, layout = pushed
    loaded = load_page(page)
    regions = open_whitespace(loaded, [n["bbox"] for n in layout["nodes"]])
    assert len(regions) == 3
    for i, (x, y, width, height) in enumerate(regions):
        for s in loaded.strokes:
            assert not any(x < px < x + width and y < py < y + height for px, py in s.points)
        for ox, oy, ow, oh in regions[i + 1 :]:
            assert x + width <= ox or ox + ow <= x or y + height <= oy or oy + oh <= y


def _with_blocks(page, *blocks):
    return page + w._to_bytes(blocks)[len(w.HEADER_V6) :]


def _group(node, item, parent):
    return [
        SceneTreeBlock(node, CrdtId(0, 0), True, parent),
        TreeNodeBlock(si.Group(node)),
        SceneGroupItemBlock(
            parent, CrdtSequenceItem(item, CrdtId(0, 0), CrdtId(0, 0), 0, node)
        ),
    ]


def test_moved_and_deleted_groups_are_not_counted_twice(pushed):
    layer, group, other = CrdtId(0, 11), CrdtId(1, 5000), CrdtId(1, 5010)
    line = w.make_line([(0, 0), (10, 10)])
    page = _with_blocks(
        pushed[0],
        *_group(group, CrdtId(1, 5001), layer),
        *w._line_blocks(group, [line], 5002),
        *_group(other, CrdtId(1, 5011), layer),
    )
    count = len(load_page(pushed[0]).strokes)
    assert len(load_page(page).strokes) == count + 1

    moved = _with_blocks(
        page,
        SceneTreeBlock(CrdtId(1, 5020), group, True, other),
        SceneGroupItemBlock(
            other, CrdtSequenceItem(CrdtId(1, 5021), CrdtId(0, 0), CrdtId(0, 0), 0, group)
        ),
    )
    assert len(load_page(moved).strokes) == count + 1

    deleted = _with_blocks(moved, SceneTreeBlock(CrdtId(1, 5030), group, False, CrdtId(0, 0)))
    assert len(load_page(deleted).strokes) == count


def test_deleted_ai_layer_is_recreated(pushed):
    page = w.annotate_page(pushed[0], NOTES)
    page = _with_blocks(page, SceneTreeBlock(CrdtId(1, 99999), ai_node(page), False, CrdtId(0, 0)))
    assert not any(s.ai_layer for s in load_page(page).strokes)
    assert any(s.ai_layer for s in load_page(w.annotate_page(page, NOTES)).strokes)


def test_paper_settings_survive_a_new_diagram(sample):
    from rm_design_mcp.mermaid_layout import layout_mermaid

    nothing = LwwValue(CrdtId(0, 0), CrdtId(0, 0))
    yes = LwwValue(CrdtId(0, 0), True)
    info = SceneInfo(nothing, yes, yes, extra_data=b"\x5c\x08\0\0\0\x7c\x05\0\0\x50\x07\0\0")
    old = _with_blocks(w._page([])[0], info)
    new, _ = w.build_diagram_page(layout_mermaid(sample), replacing=old)
    assert w._raw_blocks(old)[-1] in w._raw_blocks(new)
    assert load_page(new).strokes
