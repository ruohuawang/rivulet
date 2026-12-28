from pathlib import Path

import pytest

from rivulet import skill_loader as skills


def make_skill(root: Path, folder: str, name: str, description: str, body: str) -> Path:
    directory = root / folder
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n{body}\n",
        encoding="utf-8",
    )
    return directory


def test_discovery_and_selected_loading(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    make_skill(root, "reports", "reports", "Generate quarterly financial reports", "REPORT BODY")
    make_skill(root, "images", "images", "Resize photographs and images", "IMAGE BODY")
    seen = []
    original = skills._read_text

    def track(path, limit):
        seen.append(path.parent.name)
        return original(path, limit)

    monkeypatch.setattr(skills, "_read_text", track)
    assert set(skills.discover_skills((root,))) == {"reports", "images"}
    assert not seen
    text = skills.skill_context("Use $reports", (root,))
    assert "REPORT BODY" in text
    assert "IMAGE BODY" not in text
    assert seen == ["reports"]
    assert skills.load_skill("reports", (root,))[1] == "REPORT BODY"
    assert seen == ["reports", "reports"]


def test_selection_and_precedence(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    make_skill(first, "a", "finance", "Generate quarterly financial reports", "FIRST")
    make_skill(second, "b", "FINANCE", "Other description", "SECOND")
    assert "FIRST" in skills.skill_context("quarterly financial reports", (first, second))
    assert skills.skill_context("play music", (first, second)) == ""
    assert skills.load_skill("FINANCE", (first, second))[1] == "FIRST"


@pytest.mark.parametrize("name", ["../escape", "a/b", r"a\b", "C:escape", "", ".."])
def test_invalid_names(tmp_path, name):
    with pytest.raises(ValueError):
        skills.load_skill(name, (tmp_path,))
    with pytest.raises(ValueError):
        skills.legacy_skill_path(name, tmp_path)


@pytest.mark.parametrize("relative", ["../secret", r"..\secret", "/secret", r"C:\secret", "a/../secret", "a//b"])
def test_resource_traversal_rejected(tmp_path, relative):
    directory = make_skill(tmp_path, "example", "example", "Example skill", "Instructions")
    skill, _ = skills.load_skill("example", (tmp_path,))
    with pytest.raises(ValueError):
        skills.read_skill_resource(skill, relative)
    (directory / "notes.md").write_text("notes", encoding="utf-8")
    assert skills.read_skill_resource(skill, "notes.md") == "notes"


def test_links_and_oversize_skipped(tmp_path):
    root = tmp_path / "skills"
    directory = make_skill(root, "example", "example", "Example skill", "Instructions")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    try:
        (directory / "linked.txt").symlink_to(outside)
    except OSError:
        pytest.skip("Creating symlinks is unavailable")
    skill, _ = skills.load_skill("example", (root,))
    with pytest.raises(ValueError):
        skills.read_skill_resource(skill, "linked.txt")
    (root / "alias").symlink_to(directory, target_is_directory=True)
    assert len(skills.discover_skills((root,))) == 1
    (directory / "SKILL.md").write_text("x" * (skills._MAX_FILE + 1), encoding="utf-8")
    assert not skills.discover_skills((root,))


def test_invalid_metadata_and_legacy_file(tmp_path):
    directory = tmp_path / "bad"
    directory.mkdir()
    (directory / "SKILL.md").write_text("---\nname: ../bad\n---\ntext", encoding="utf-8")
    assert not skills.discover_skills((tmp_path,))
    (tmp_path / "old.yaml").write_text("name: old", encoding="utf-8")
    assert skills.legacy_skill_path("old", tmp_path).name == "old.yaml"


def test_core_explicit_skill_injected(tmp_path, monkeypatch):
    from rivulet.core import Agent

    monkeypatch.setenv("RIVULET_WORKSPACE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    make_skill(tmp_path / "skills", "example", "example", "Example procedures", "CHECK THE OUTPUT")
    agent = Agent.__new__(Agent)
    agent.system_prompt = "base"
    agent.session_id = None
    agent.load_local_skill("example")
    assert "CHECK THE OUTPUT" in agent._format_system_prompt()


def test_stream_prompt_and_chinese_selection(tmp_path, monkeypatch):
    from rivulet.stream.prompts import task_prompt

    monkeypatch.setenv("RIVULET_WORKSPACE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    make_skill(tmp_path / "skills", "review", "review", "检查季度财务报告的合计和明细", "核对金额")
    prompt = task_prompt("请检查季度财务报告", 800, 600)
    assert "核对金额" in prompt
    assert "核对金额" not in task_prompt("打开浏览器", 800, 600)
