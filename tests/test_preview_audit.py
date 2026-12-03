from pathlib import Path

from coding_agents_sync.audit import audit_sources
from coding_agents_sync.sources import load_sources
from coding_agents_sync.sync import run_sync


def _skill(root: Path, body: str) -> Path:
    skill = root / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(f"---\ndescription: Demo.\n---\n\n{body}\n")
    return skill


def test_audit_reports_hidden_characters_and_broken_skill_links(tmp_path: Path):
    _skill(tmp_path, f"Tag{chr(0xE0041)} and [a guide](references/missing.md).")

    found = {(d.level, d.message) for d in audit_sources(load_sources(tmp_path))}

    assert found == {
        ("error", "hidden character U+E0041 on line 5"),
        ("warning", "broken local link references/missing.md"),
    }


def test_diff_prints_the_pending_change_and_writes_nothing(tmp_path: Path, capsys):
    config, home = tmp_path / "config", tmp_path / "home"
    (config / "rules").mkdir(parents=True)
    home.mkdir()
    (config / "rules" / "style.md").write_text(
        "---\ndescription: Style.\n---\n\nOne.\n"
    )
    run_sync(config_root=config, home=home)
    (config / "rules" / "style.md").write_text(
        "---\ndescription: Style.\n---\n\nTwo.\n"
    )
    capsys.readouterr()

    drift = run_sync(config_root=config, home=home, diff=True)

    printed = capsys.readouterr().out
    assert "-One.\n+Two.\n" in printed
    assert drift
    assert (home / ".claude" / "rules" / "style.md").read_text() == "One.\n"
