import re
from pathlib import Path

from coding_agents_sync.limits import TOOL_DECISIONS
from coding_agents_sync.sources import PERMISSION_TOOLS

DOCUMENT = Path(__file__).parents[1] / "docs/source-format.md"
COLUMNS = ("claude", "codex", "opencode", "pi", "antigravity")


def test_the_documented_tool_matrix_is_the_table() -> None:
    cells = "".join(r" \| ([a-z, ]+)" for _ in COLUMNS)
    rows = re.findall(rf"^\| `(\w+)`{cells} \|$", DOCUMENT.read_text(), re.MULTILINE)
    documented = {
        (target, tool): frozenset(
            ("allow", "ask", "deny") if cell == "any" else cell.split(", ")
        )
        for tool, *row in rows
        for target, cell in zip(COLUMNS, row, strict=True)
    }

    assert [tool for tool, *_ in rows] == list(PERMISSION_TOOLS)
    assert documented == {
        (target, tool): decisions
        for target, tools in TOOL_DECISIONS.items()
        for tool, decisions in tools.items()
    }
