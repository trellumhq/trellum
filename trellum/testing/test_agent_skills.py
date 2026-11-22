"""Built-in agent skills: single source of truth across CLI setup, guide and removal."""
from __future__ import annotations

from trellum.agent import agentdoc, agentremoval, agentsetup, skills
from trellum.cli import main


def test_bundled_skills_resolve_through_agentdoc_and_guide_cli(capsys):
    for topic, (slug, _) in skills.SKILL_TOPICS.items():
        raw = skills.read_skill(slug)
        assert raw is not None and raw.startswith(f"---\nname: {slug}\n")
        section = agentdoc.guide(topic)
        assert section is not None
        assert section.heading.startswith("# ")
        assert len(section.body) > 200

    assert main(["guide", "skills"]) == 0
    out = capsys.readouterr().out
    assert "# Trellum Analyst" in out
    assert "# Trellum Report Design" in out
    assert "Do not add a supporting or raw `DataTable` at the bottom by default." in out


def test_setup_installs_skills_and_preserves_user_edits_on_rerun_and_remove(tmp_path, capsys):
    rows = dict(agentsetup.write_project_files(tmp_path))
    expected_paths = [
        f"{base}/{slug}/SKILL.md"
        for slug, _ in skills.SKILL_TOPICS.values()
        for base in skills.SKILL_ROOTS
    ]
    for rel in expected_paths:
        assert rows[rel] == "created"
        assert (tmp_path / rel).is_file()

    # Re-running is idempotent.
    second = dict(agentsetup.write_project_files(tmp_path))
    for rel in expected_paths:
        assert second[rel] == "current"

    # Editing one installed skill protects it from both rerun and removal.
    edited = tmp_path / ".agents/skills/trellum-design/SKILL.md"
    edited.write_text("# Custom design rules\n", encoding="utf-8")
    third = dict(agentsetup.write_project_files(tmp_path))
    assert third[".agents/skills/trellum-design/SKILL.md"] == "kept"
    assert edited.read_text(encoding="utf-8") == "# Custom design rules\n"

    removed = {r.name: r for r in agentremoval.remove(tmp_path)}
    assert removed[".agents/skills/trellum-design/SKILL.md"].status == "kept"
    assert edited.read_text(encoding="utf-8") == "# Custom design rules\n"
    assert removed[".agents/skills/trellum-analyst/SKILL.md"].status == "deleted"
    assert not (tmp_path / ".agents/skills/trellum-analyst").exists()
    assert removed[".claude/skills/trellum-analyst/SKILL.md"].status == "deleted"
    assert removed[".claude/skills/trellum-design/SKILL.md"].status == "deleted"
    assert not (tmp_path / ".claude/skills").exists()

    # Summary advertises the installed skills.
    summary = "\n".join(agentsetup.setup_summary(tmp_path, list(rows.items())))
    assert "skills    .agents/skills, .claude/skills  (trellum-analyst, trellum-design)" in summary


def test_symlinked_skill_dir_is_never_followed_or_deleted(tmp_path):
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    target = outside / "SKILL.md"
    target.write_text("outside secret\n", encoding="utf-8")
    (project / ".agents").mkdir()
    (project / ".agents/skills").symlink_to(outside, target_is_directory=True)

    written = dict(agentsetup.write_project_files(project))
    assert written[".agents/skills/trellum-analyst/SKILL.md"] == "unreadable"
    assert target.read_text(encoding="utf-8") == "outside secret\n"

    removed = {r.name: r for r in agentremoval.remove(project)}
    assert removed[".agents/skills/trellum-analyst/SKILL.md"].status == "kept"
    assert target.read_text(encoding="utf-8") == "outside secret\n"
