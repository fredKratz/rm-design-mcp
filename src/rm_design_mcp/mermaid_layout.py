"""Mermaid flowchart -> Graphviz layout -> reMarkable page coordinates.

Everything returned from here is in v6 page space: x = 0 is the horizontal
centre of the page, y = 0 is the top, and y grows downwards.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field

import graphviz

from . import strokes

X_MIN, X_MAX = -620.0, 620.0
Y_MIN, Y_MAX = 120.0, 1750.0

FONT_SIZE = 30.0
EDGE_FONT_SIZE = 24.0
FRAME_GAP = 70.0  # clear space between neighbouring frames
NODE_WRAPS = (330.0, 230.0)
EDGE_WRAP = 200.0
MAX_UPSCALE = 1.5
MIN_LEGIBLE_FONT = 14.0

# MCP clients often launch servers with a bare PATH that lacks Homebrew.
_EXTRA_PATHS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin")


class MermaidError(ValueError):
    """The Mermaid source could not be parsed or laid out."""


@dataclass
class Node:
    id: str
    label: str
    shape: str = "rect"  # rect | round | stadium | db | diamond
    # Filled in by layout(): the label as wrapped, top-left corner and size.
    text: str = ""
    x: float = 0.0
    y: float = 0.0
    w: float = 0.0
    h: float = 0.0


@dataclass
class Edge:
    src: str
    dst: str
    label: str = ""
    arrow: bool = True
    dashed: bool = False
    both: bool = False  # an arrowhead at each end
    # Filled in by layout().
    text: str = ""
    points: list[tuple[float, float]] = field(default_factory=list)
    label_center: tuple[float, float] | None = None


@dataclass
class Group:
    """A Mermaid subgraph, drawn as a titled frame. Edges may end on it."""

    id: str
    label: str
    parent: str | None = None
    members: list[str] = field(default_factory=list)
    # Filled in by layout().
    x: float = 0.0
    y: float = 0.0
    w: float = 0.0
    h: float = 0.0
    label_center: tuple[float, float] | None = None


@dataclass
class Diagram:
    direction: str
    nodes: dict[str, Node]
    edges: list[Edge]
    groups: dict[str, Group] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    font_size: float = FONT_SIZE
    edge_font_size: float = EDGE_FONT_SIZE


# --------------------------------------------------------------------------
# Parsing

_FENCE = re.compile(r"```mermaid[^\n]*\n(.*?)```", re.S)
_HEADER = re.compile(r"(?:flowchart|graph)(?:\s+(TD|TB|BT|LR|RL))?\s*(?:;|$)")
_IGNORED = re.compile(r"(?:style|classDef|class|click|linkStyle|direction)\b")
_ID = re.compile(r"\w+(?:[-.]\w+)*")
_CLASS_SUFFIX = re.compile(r":::[\w-]+")

# Longest opener first, so "[(" is tried before "[".
_SHAPES = [
    ("[(", ")]", "db"),
    ("([", "])", "stadium"),
    ("((", "))", "stadium"),
    ("[", "]", "rect"),
    ("(", ")", "round"),
    ("{", "}", "diamond"),
]

_EDGE = re.compile(
    r"""\s*(?P<back><)?(?:
        (?P<plain>-{2,}>|-{3,}|-\.+->|-\.+-|={2,}>|={3,})\s*(?:\|(?P<pipe>[^|]*)\|)?
      | (?P<open>--|-\.|==)\s*(?P<text>[^\s|>-].*?)\s*(?P<close>-{2,}>|-{3,}|\.+->|\.+-|={2,}>|={3,})
    )\s*""",
    re.X,
)


def extract_mermaid(source: str) -> str:
    """Accept bare Mermaid, or Markdown containing a ```mermaid fence."""
    match = _FENCE.search(source)
    return match.group(1) if match else source


def _clean_label(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = text[1:-1]
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I).replace("\\n", "\n")
    return "\n".join(part.strip() for part in text.split("\n")).strip()


def _split_statements(line: str) -> list[str]:
    """Split on ';' outside brackets and quotes."""
    parts, depth, quoted, start = [], 0, False, 0
    for i, ch in enumerate(line):
        if ch == '"':
            quoted = not quoted
        elif quoted:
            continue
        elif ch in "[({":
            depth += 1
        elif ch in "])}":
            depth -= 1
        elif ch == ";" and depth <= 0:
            parts.append(line[start:i])
            start = i + 1
    parts.append(line[start:])
    return [p.strip() for p in parts if p.strip()]


def _find_close(text: str, start: int, closer: str) -> int:
    quoted = False
    for i in range(start, len(text)):
        if text[i] == '"':
            quoted = not quoted
        elif not quoted and text.startswith(closer, i):
            return i
    return -1


def _parse_node(text: str, pos: int, nodes: dict[str, Node], line: str) -> tuple[str, int]:
    match = _ID.match(text, pos)
    if not match:
        raise MermaidError(f"Expected a node at {text[pos:]!r} in line: {line!r}")
    node_id, pos = match.group(), match.end()
    label = shape = None
    for opener, closer, name in _SHAPES:
        if text.startswith(opener, pos):
            end = _find_close(text, pos + len(opener), closer)
            if end < 0:
                raise MermaidError(f"Unclosed {opener!r} for node {node_id!r} in line: {line!r}")
            label, shape = _clean_label(text[pos + len(opener) : end]), name
            pos = end + len(closer)
            break
    if suffix := _CLASS_SUFFIX.match(text, pos):
        pos = suffix.end()
    node = nodes.setdefault(node_id, Node(node_id, node_id))
    if shape is not None:
        node.label, node.shape = label or node_id, shape
    return node_id, pos


def _parse_group(text: str, pos: int, nodes: dict[str, Node], line: str) -> tuple[list[str], int]:
    """Parse "A & B & C"."""
    ids = []
    while True:
        node_id, pos = _parse_node(text, pos, nodes, line)
        ids.append(node_id)
        amp = re.compile(r"\s*&\s*").match(text, pos)
        if not amp:
            return ids, pos
        pos = amp.end()


def _parse_subgraph(stmt: str, parent: str | None, count: int) -> Group:
    rest = stmt[len("subgraph") :].strip()
    match = re.fullmatch(r"([\w.-]+)\s*\[(.*)\]", rest)
    if match:
        return Group(match.group(1), _clean_label(match.group(2)), parent)
    title = _clean_label(rest)
    return Group(title or f"subgraph {count + 1}", title, parent)


def parse(source: str) -> Diagram:
    lines = extract_mermaid(source).splitlines()
    direction: str | None = None
    nodes: dict[str, Node] = {}
    edges: list[Edge] = []
    warnings: list[str] = []
    groups: dict[str, Group] = {}
    home: dict[str, str] = {}  # node id -> the subgraph it was first mentioned in
    stack: list[str] = []

    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("%%"):
            continue
        if direction is None:
            header = _HEADER.match(line)
            if not header:
                raise MermaidError(
                    f"Only 'flowchart' (or 'graph') diagrams are supported, got: {line!r}"
                )
            direction = header.group(1) or "TB"
            direction = "TB" if direction == "TD" else direction
            line = line[header.end() :]
        for stmt in _split_statements(line):
            if stmt == "end":
                if not stack:
                    raise MermaidError("Found 'end' without a matching 'subgraph'")
                stack.pop()
                continue
            if re.match(r"subgraph\b", stmt):
                group = _parse_subgraph(stmt, stack[-1] if stack else None, len(groups))
                if group.id in groups:
                    raise MermaidError(f"Two subgraphs are both called {group.id!r}")
                groups[group.id] = group
                stack.append(group.id)
                continue
            if _IGNORED.match(stmt) and not _EDGE.search(stmt):
                warnings.append(f"Ignored styling statement: {stmt!r}")
                continue
            left, pos = _parse_group(stmt, 0, nodes, stmt)
            mentioned = list(left)
            while pos < len(stmt):
                match = _EDGE.match(stmt, pos)
                if not match:
                    raise MermaidError(f"Could not parse {stmt[pos:]!r} in line: {stmt!r}")
                arrow = match.group("plain") or match.group("open") + match.group("close")
                label = _clean_label(match.group("pipe") or match.group("text") or "")
                right, pos = _parse_group(stmt, match.end(), nodes, stmt)
                mentioned += right
                both = bool(match.group("back"))
                edges += [
                    Edge(a, b, label, arrow=arrow.endswith(">"), dashed="." in arrow, both=both)
                    for a in left
                    for b in right
                ]
                left = right
            if stack:
                for node_id in mentioned:
                    home.setdefault(node_id, stack[-1])

    if stack:
        raise MermaidError(f"Subgraph {stack[-1]!r} has no matching 'end'")
    for group_id in groups:  # "Frame --> A" refers to the frame, not to a node
        nodes.pop(group_id, None)
    if not nodes:
        raise MermaidError("The diagram has no nodes.")
    for node_id, group_id in home.items():
        if node_id in nodes:
            groups[group_id].members.append(node_id)
    for group_id in reversed(list(groups)):  # children come after their parents
        if not _nodes_in(groups, group_id):
            if any(group_id in (e.src, e.dst) for e in edges):
                raise MermaidError(f"Subgraph {group_id!r} is empty but has edges")
            warnings.append(f"Empty subgraph not drawn: {group_id!r}")
            del groups[group_id]
    return Diagram(direction or "TB", nodes, edges, groups, warnings)


def _nodes_in(groups: dict[str, Group], group_id: str) -> list[str]:
    found = list(groups[group_id].members)
    for child in groups.values():
        if child.parent == group_id:
            found += _nodes_in(groups, child.id)
    return found


# --------------------------------------------------------------------------
# Layout


def _node_size(node: Node) -> tuple[float, float]:
    w, h = strokes.text_size(node.text, FONT_SIZE)
    w, h = max(w + 48, 120), h + 44
    if node.shape == "diamond":
        return w * 1.5, h * 1.7
    if node.shape == "db":
        # The lid and base take up three ellipse radii that the text must stay clear of.
        return w, (h - 16) / (1 - 3 * strokes.DB_ELLIPSE)
    if node.shape == "stadium":
        return w + 24, h
    return w, h


def _run_dot(source: str) -> dict:
    path = os.environ.get("PATH", "").split(os.pathsep)
    os.environ["PATH"] = os.pathsep.join(path + [p for p in _EXTRA_PATHS if p not in path])
    try:
        return json.loads(graphviz.Source(source).pipe(format="json"))
    except graphviz.ExecutableNotFound as exc:
        raise MermaidError(
            "Graphviz 'dot' was not found. Install it with 'brew install graphviz' "
            "or 'apt install graphviz'."
        ) from exc


def _sample_spline(pos: str) -> list[tuple[float, float]]:
    """Turn a Graphviz edge 'pos' (piecewise cubic Bezier) into a polyline."""
    start = end = None
    ctrl: list[tuple[float, float]] = []
    for token in pos.split():
        if token.startswith("e,"):
            end = tuple(float(v) for v in token[2:].split(","))
        elif token.startswith("s,"):
            start = tuple(float(v) for v in token[2:].split(","))
        else:
            ctrl.append(tuple(float(v) for v in token.split(",")))
    out = [ctrl[0]]
    for i in range(0, len(ctrl) - 3, 3):
        p0, p1, p2, p3 = ctrl[i : i + 4]
        for step in range(1, 13):
            t = step / 12
            a, b, c, d = (1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t**3
            out.append(tuple(a * p0[k] + b * p1[k] + c * p2[k] + d * p3[k] for k in (0, 1)))
    return ([start] if start else []) + out + ([end] if end else [])


def _label_table(text: str, size: float) -> str:
    """An invisible label that reserves exactly the room our stroke font needs."""
    w, h = strokes.text_size(text, size)
    return (
        f'<<TABLE BORDER="0" FIXEDSIZE="TRUE" WIDTH="{w + 20:.0f}" '
        f'HEIGHT="{h + 12:.0f}"><TR><TD></TD></TR></TABLE>>'
    )


def _dot_source(diagram: Diagram, index: dict[str, str], columns: dict[str, int]) -> str:
    """Describe the diagram to dot.

    Labels never reach dot: nodes are referred to by index and sized by us.
    `columns` stacks a frame's members in that many columns; frames it leaves
    out spread into one wide row.
    """
    dot = [
        "digraph {",
        f"graph [rankdir={diagram.direction}, nodesep=0.5, ranksep=0.7, compound=true];",
        'node [fixedsize=true, label=""];',
        "edge [arrowhead=none];",
    ]
    for node_id, node in diagram.nodes.items():
        w, h = _node_size(node)
        # Edges stop at the outline dot knows about, so it has to match ours.
        shape = "diamond" if node.shape == "diamond" else "box"
        dot.append(
            f"{index[node_id]} [shape={shape}, width={w / 72:.4f}, height={h / 72:.4f}];"
        )

    clusters = {group_id: f"cluster_{i}" for i, group_id in enumerate(diagram.groups)}
    linked = {end for e in diagram.edges for end in (e.src, e.dst)}

    def add_group(group: Group) -> None:
        dot.append(f"subgraph {clusters[group.id]} {{ margin={20 + FRAME_GAP / 2:.0f};")
        if group.label:
            dot.append(f"label={_label_table(group.label, EDGE_FONT_SIZE)};")
        dot.extend(f"{index[m]};" for m in group.members)
        if group.id in columns:
            wide = columns[group.id]
            loose = [m for m in group.members if m not in linked]
            loose += [m for m in group.members if m in linked]
            dot.extend(
                f"{index[a]} -> {index[b]} [style=invis];" for a, b in zip(loose, loose[wide:])
            )
        for child in diagram.groups.values():
            if child.parent == group.id:
                add_group(child)
        dot.append("}")

    for group in diagram.groups.values():
        if group.parent is None:
            add_group(group)

    for i, edge in enumerate(diagram.edges):
        attrs = [f'id="e{i}"']
        ends = []
        for end, clip in ((edge.src, "ltail"), (edge.dst, "lhead")):
            if end in clusters:
                # dot only joins nodes; aim at a member and clip at the frame.
                members = _nodes_in(diagram.groups, end)
                attrs.append(f"{clip}={clusters[end]}")
                end = members[len(members) // 2]
            ends.append(index[end])
        if edge.text:
            attrs.append(f"label={_label_table(edge.text, EDGE_FONT_SIZE)}")
        dot.append(f"{ends[0]} -> {ends[1]} [{', '.join(attrs)}];")
    dot.append("}")
    return "\n".join(dot)


def _wrap(text: str, size: float, width: float) -> str:
    """Wrap between words, widening for a long word instead of breaking it."""
    longest = max((strokes.text_size(word, size)[0] for word in text.split()), default=0)
    return strokes.wrap_text(text, size, max(width, min(longest + 1, 600.0)))


def _onto_frame(point: tuple[float, float], group: Group) -> tuple[float, float]:
    """The nearest spot on a frame to a point just outside it."""
    return (
        max(group.x, min(point[0], group.x + group.w)),
        max(group.y, min(point[1], group.y + group.h)),
    )


def layout(diagram: Diagram, bottom: float = Y_MAX) -> Diagram:
    """Compute positions in place, scaled and centred inside the page margins.

    `bottom` keeps the diagram above that line, to leave room for notes.
    """
    for edge in diagram.edges:
        edge.text = _wrap(edge.label, EDGE_FONT_SIZE, EDGE_WRAP)
    index = {node_id: f"n{i}" for i, node_id in enumerate(diagram.nodes)}

    def fit(result: dict) -> tuple[float, list[float]]:
        x0, y0, x1, y1 = box = [float(v) for v in result["bb"].split(",")]
        across = (X_MAX - X_MIN) / max(x1 - x0, 1.0)
        down = (bottom - Y_MIN) / max(y1 - y0, 1.0)
        return min(across, down, MAX_UPSCALE), box

    def attempt(wrap: float, columns: dict[str, int]) -> tuple[float, float, dict]:
        for node in diagram.nodes.values():
            node.text = _wrap(node.label, FONT_SIZE, wrap)
        result = _run_dot(_dot_source(diagram, index, columns))
        return fit(result)[0], wrap, result

    # A frame's members can sit in a row or be stacked. Start from every frame stacked
    # alike, then adjust one at a time, and keep whatever leaves the text largest.
    stackable = {
        g.id: len(g.members)
        for g in diagram.groups.values()
        if len(g.members) > 1
        and not any(e.src in g.members and e.dst in g.members for e in diagram.edges)
    }
    best = attempt(NODE_WRAPS[0], {})
    for wrap in NODE_WRAPS if best[0] < 1 else ():
        choice: dict[str, int] = {}
        local = attempt(wrap, choice)
        for wide in (1, 2, 3) if stackable else ():
            trial = {g: wide for g, size in stackable.items() if size > wide}
            if (result := attempt(wrap, trial))[0] > local[0]:
                local, choice = result, trial
        for group_id, size in stackable.items():
            for wide in range(1, min(size, 4)):
                trial = choice | {group_id: wide}
                if trial != choice and (result := attempt(wrap, trial))[0] > local[0]:
                    local, choice = result, trial
        if local[0] > best[0]:
            best = local
    _, wrap, result = best
    for node in diagram.nodes.values():
        node.text = _wrap(node.label, FONT_SIZE, wrap)
    scale, (x0, y0, x1, y1) = fit(result)
    left = (X_MIN + X_MAX) / 2 - (x1 - x0) * scale / 2
    top = (Y_MIN + bottom) / 2 - (y1 - y0) * scale / 2

    def to_page(point) -> tuple[float, float]:
        # Graphviz y grows upwards; the page's grows downwards.
        return left + (point[0] - x0) * scale, top + (y1 - point[1]) * scale

    by_name = {obj["name"]: obj for obj in result.get("objects", [])}
    for node_id, node in diagram.nodes.items():
        obj = by_name[index[node_id]]
        cx, cy = to_page([float(v) for v in obj["pos"].split(",")])
        node.w, node.h = float(obj["width"]) * 72 * scale, float(obj["height"]) * 72 * scale
        node.x, node.y = cx - node.w / 2, cy - node.h / 2
    for i, group in enumerate(diagram.groups.values()):
        obj = by_name[f"cluster_{i}"]
        gx0, gy0, gx1, gy1 = (float(v) for v in obj["bb"].split(","))
        # dot packs clusters edge to edge, so each frame is drawn inside its cluster.
        inset = FRAME_GAP / 2
        group.x, group.y = to_page((gx0 + inset, gy1 - inset))
        group.w = (gx1 - gx0 - 2 * inset) * scale
        group.h = (gy1 - gy0 - 2 * inset) * scale
        if "lp" in obj:
            lx, ly = to_page([float(v) for v in obj["lp"].split(",")])
            group.label_center = (lx, ly + inset * scale)
    for obj in result.get("edges", []):
        if not obj.get("id", "").startswith("e"):
            continue  # an invisible edge that only arranges a frame
        edge = diagram.edges[int(obj["id"][1:])]
        edge.points = [to_page(p) for p in _sample_spline(obj["pos"])]
        if edge.src in diagram.groups:
            edge.points[0] = _onto_frame(edge.points[0], diagram.groups[edge.src])
        if edge.dst in diagram.groups:
            edge.points[-1] = _onto_frame(edge.points[-1], diagram.groups[edge.dst])
        if edge.text and "lp" in obj:
            edge.label_center = to_page([float(v) for v in obj["lp"].split(",")])

    diagram.font_size = FONT_SIZE * scale
    diagram.edge_font_size = EDGE_FONT_SIZE * scale
    if diagram.edge_font_size < MIN_LEGIBLE_FONT:
        sideways = diagram.direction in ("LR", "RL")
        diagram.warnings.append(
            f"The diagram was shrunk to {scale:.0%} to fit one page, so text may be hard to read. "
            + ("Try 'flowchart TD', which suits a portrait page, or split" if sideways else "Split")
            + " it across pages."
        )
    return diagram


def layout_mermaid(source: str, bottom: float = Y_MAX) -> Diagram:
    return layout(parse(source), bottom)
