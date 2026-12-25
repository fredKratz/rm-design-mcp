import pytest

from rm_design_mcp import mermaid_layout as ml


def test_parses_sample(sample):
    d = ml.parse(sample)
    assert d.direction == "TB"
    assert {n.id: (n.label, n.shape) for n in d.nodes.values()} == {
        "client": ("Web Client", "rect"),
        "api": ("API Gateway", "round"),
        "worker": ("Worker", "rect"),
        "db": ("Postgres", "db"),
    }
    assert [(e.src, e.dst, e.label) for e in d.edges] == [
        ("client", "api", ""),
        ("api", "worker", "enqueue job"),
        ("api", "db", ""),
        ("worker", "db", "write result"),
    ]


def test_syntax_variants():
    d = ml.parse(
        """```mermaid
        graph LR; A["x; [y]"] --> B & C --> D{ok?}
        %% comment
        A -- text label --> D
        A -.-> E([s]):::hot
        B --- C
        web-app==>B
        ```"""
    )
    assert d.direction == "LR"
    assert d.nodes["A"].label == "x; [y]"
    assert d.nodes["D"].shape == "diamond"
    assert d.nodes["E"].shape == "stadium"
    edges = {(e.src, e.dst): e for e in d.edges}
    assert {("A", "B"), ("A", "C"), ("B", "D"), ("C", "D"), ("web-app", "B")} <= set(edges)
    assert edges["A", "D"].label == "text label"
    assert edges["A", "E"].dashed
    assert not edges["B", "C"].arrow


FRAMES = """flowchart TB
subgraph Store["Data (all of it)"]
  A["one"]
  B["two"]
  C["three"]
  subgraph Deep
    D[(four)]
  end
end
subgraph Clients
  X --> Y
end
Clients <-->|"read & write"| Store
Y -.-> D
style A fill:#fff
"""


def test_subgraphs():
    d = ml.parse(FRAMES)
    assert set(d.nodes) == {"A", "B", "C", "D", "X", "Y"}
    assert {g.id: (g.label, g.parent, g.members) for g in d.groups.values()} == {
        "Store": ("Data (all of it)", None, ["A", "B", "C"]),
        "Deep": ("Deep", "Store", ["D"]),
        "Clients": ("Clients", None, ["X", "Y"]),
    }
    link = next(e for e in d.edges if e.src == "Clients")
    assert (link.dst, link.both, link.arrow, link.label) == ("Store", True, True, "read & write")
    assert len(d.warnings) == 1  # only the styling


def test_frames_contain_their_members_and_edges_stop_at_them():
    d = ml.layout_mermaid(FRAMES)
    for group in d.groups.values():
        for member in ml._nodes_in(d.groups, group.id):
            n = d.nodes[member]
            assert group.x < n.x and n.x + n.w < group.x + group.w
            assert group.y < n.y and n.y + n.h < group.y + group.h
    link = next(e for e in d.edges if e.src == "Clients")
    for (x, y), g in ((link.points[0], d.groups["Clients"]), (link.points[-1], d.groups["Store"])):
        assert min(abs(y - g.y), abs(y - g.y - g.h), abs(x - g.x), abs(x - g.x - g.w)) < 3


@pytest.mark.parametrize(
    "bad", ["sequenceDiagram\nA->>B: hi", "flowchart TD\nA[oops --> B", "flowchart TD\nA ~~ B", "",
     "flowchart TD\nsubgraph S\nA", "flowchart TD\nA\nend"]
)
def test_bad_input_is_an_error(bad):
    with pytest.raises(ml.MermaidError):
        ml.parse(bad)


@pytest.mark.parametrize("direction", ["TD", "LR", "BT", "RL"])
@pytest.mark.parametrize("size", [1, 4, 30])
def test_layout_in_bounds_without_overlap(direction, size):
    source = f"flowchart {direction}\nn0[Start]\n" + "\n".join(
        f"n{i // 2}[Service number {i // 2}] -->|label {i}| n{i}[Service number {i}]"
        for i in range(1, size)
    )
    d = ml.layout_mermaid(source)
    nodes = list(d.nodes.values())
    points = [(n.x, n.y) for n in nodes] + [(n.x + n.w, n.y + n.h) for n in nodes]
    points += [p for e in d.edges for p in e.points]
    for x, y in points:
        assert ml.X_MIN - 1 <= x <= ml.X_MAX + 1
        assert ml.Y_MIN - 1 <= y <= ml.Y_MAX + 1
    for i, a in enumerate(nodes):
        for b in nodes[i + 1 :]:
            assert (
                a.x + a.w <= b.x + 0.1 or b.x + b.w <= a.x + 0.1
                or a.y + a.h <= b.y + 0.1 or b.y + b.h <= a.y + 0.1
            )  # fmt: skip


def test_direction_flows_down_the_page(sample):
    d = ml.layout_mermaid(sample)
    assert d.nodes["client"].y < d.nodes["api"].y < d.nodes["db"].y


def test_edges_touch_the_diamond_outline():
    d = ml.layout_mermaid("flowchart TD\nA{ok?} --> B\nA --> C")
    a = d.nodes["A"]
    for edge in d.edges:
        x, y = edge.points[0]
        # On the outline of a diamond, |dx|/half-width + |dy|/half-height is 1.
        reach = abs(x - a.x - a.w / 2) / (a.w / 2) + abs(y - a.y - a.h / 2) / (a.h / 2)
        assert abs(reach - 1) < 0.05


def test_neighbouring_frames_do_not_crowd_each_other():
    d = ml.layout_mermaid(FRAMES)
    a, b = d.groups["Clients"], d.groups["Store"]
    gap = max(a.x - b.x - b.w, b.x - a.x - a.w, a.y - b.y - b.h, b.y - a.y - a.h)
    assert gap > ml.FRAME_GAP * 0.4


def test_bottom_leaves_room_for_notes(sample):
    d = ml.layout_mermaid(sample, bottom=900)
    assert max(n.y + n.h for n in d.nodes.values()) <= 901


def test_labels_fit_inside_their_shapes():
    long = "desk.db (SQLite)<br/>tasks, leases, provenance,<br/>failures, reviews"
    d = ml.layout_mermaid(f'flowchart TD\nA[("{long}")] --> B["_Dashboard.md (auto-synced)"]')
    for n in d.nodes.values():
        w, h = ml.strokes.text_size(n.text, d.font_size)
        room = n.h * (1 - 3 * ml.strokes.DB_ELLIPSE) if n.shape == "db" else n.h
        assert w < n.w and h < room
    assert "_Dashboard.md" in d.nodes["B"].text
