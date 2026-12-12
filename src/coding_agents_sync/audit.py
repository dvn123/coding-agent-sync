"""Content checks on the sources every agent will read: text an agent reads
but a reviewer cannot see, and a skill link to a file the skill does not ship.
"""

import re
import unicodedata
from collections.abc import Iterator
from pathlib import Path

from .output.plan import Diagnostic
from .sources import SourceBundle
from .targets.support import bundled_files

# Characters that reorder or hide text: bidirectional controls and the tag
# block, which spells ASCII invisibly. Any other format character is a warning.
BIDI = frozenset(map(chr, (*range(0x202A, 0x202F), *range(0x2066, 0x206A))))
NON_ASCII = re.compile(r"[^\x00-\x7f]")
# A relative Markdown link target, without a scheme, an anchor, or a variable.
LINK = re.compile(r"\]\((?!#|/|~|\$|<|[a-z][a-z0-9+.-]*:)([^)\s#]+)")


def _hidden(text: str) -> Iterator[tuple[int, str, bool]]:
    # A leading byte-order mark is an encoding signature, not hidden text.
    for number, line in enumerate(text.removeprefix("\ufeff").splitlines(), 1):
        # Every format character is outside ASCII.
        for match in NON_ASCII.finditer(line):
            character = match.group()
            if unicodedata.category(character) != "Cf":
                continue
            severe = character in BIDI or 0xE0000 <= ord(character) <= 0xE007F
            yield number, f"U+{ord(character):04X}", severe


def audit_text(path: Path, text: str) -> Iterator[Diagnostic]:
    for number, code, severe in _hidden(text):
        yield Diagnostic(
            "error" if severe else "warning",
            f"hidden character {code} on line {number}",
            path,
        )


def audit_sources(sources: SourceBundle) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    for source in (
        *sources.globals,
        *sources.rules,
        *sources.commands,
        *sources.agents,
    ):
        diagnostics.extend(audit_text(source.path, source.path.read_text()))
    for skill in sources.skills:
        files = bundled_files(skill.source_dir)[0]
        for relative, content in files.items():
            try:
                text = content.decode()
            except UnicodeDecodeError:
                continue
            path = skill.source_dir / relative
            diagnostics.extend(audit_text(path, text))
            if relative.suffix != ".md":
                continue
            for target in LINK.findall(text):
                if not (path.parent / target).exists():
                    diagnostics.append(
                        Diagnostic("warning", f"broken local link {target}", path)
                    )
    return diagnostics
