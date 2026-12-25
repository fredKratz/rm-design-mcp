from pathlib import Path

import pytest

from rm_design_mcp.mermaid_layout import layout_mermaid
from rm_design_mcp.rm_writer import build_diagram_page

SAMPLE = (Path(__file__).parent / "fixtures" / "sample_system.mmd").read_text()


@pytest.fixture
def sample() -> str:
    return SAMPLE


@pytest.fixture
def pushed():
    """(page bytes, layout record) for the sample diagram."""
    return build_diagram_page(layout_mermaid(SAMPLE))
