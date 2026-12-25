import io

from PIL import Image
from rmscene import read_tree
from rmscene import scene_items as si

from rm_design_mcp.rm_reader import load_page, render_png
from rm_design_mcp.rm_writer import PAGE_X, PAGE_Y


def test_page_is_valid_v6_with_a_single_named_layer(pushed):
    page, _ = pushed
    layers = read_tree(io.BytesIO(page)).root.children.values()
    assert [layer.label.value for layer in layers] == ["Layer 1"]


def test_strokes_match_layout_and_stay_on_the_page(pushed):
    page, layout = pushed
    lines = [i for i in read_tree(io.BytesIO(page)).walk() if isinstance(i, si.Line)]
    assert len(lines) == sum(len(i["strokes"]) for i in layout["nodes"] + layout["edges"])
    assert len(layout["nodes"]) == len(layout["edges"]) == 4
    for point in (p for line in lines for p in line.points):
        assert PAGE_X[0] <= point.x <= PAGE_X[1]
        assert PAGE_Y[0] <= point.y <= PAGE_Y[1]


def test_png_has_ink_where_the_nodes_are(pushed):
    page, layout = pushed
    png, info = render_png(load_page(page))
    image = Image.open(io.BytesIO(png)).convert("L")
    assert abs(image.width - 1405) <= 2 and abs(image.height - 1873) <= 2
    assert image.getpixel((5, 5)) == 255
    for node in layout["nodes"]:
        x, y, w, h = node["bbox"]
        left, top = x - info["origin_x"], y - info["origin_y"]
        crop = image.crop((int(left), int(top), int(left + w), int(top + h)))
        assert crop.getextrema()[0] < 100, node["id"]


def test_missing_page_renders_blank():
    png, _ = render_png(load_page(None))
    assert Image.open(io.BytesIO(png)).convert("L").getextrema() == (255, 255)
