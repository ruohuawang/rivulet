from rivulet.project_context import project_instructions, MAX_PROJECT_INSTRUCTIONS


def test_project_instructions_are_bounded_and_explicit(tmp_path):
    (tmp_path / "AGENTS.md").write_text("x" * (MAX_PROJECT_INSTRUCTIONS + 10), encoding="utf-8")
    assert "已截断" in project_instructions(tmp_path)
    assert project_instructions(tmp_path).count("x") == MAX_PROJECT_INSTRUCTIONS


def test_no_project_marker_no_implicit_read(tmp_path, monkeypatch):
    monkeypatch.delenv("RIVULET_PROJECT_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "AGENTS.md").write_text("convention", encoding="utf-8")
    assert project_instructions() == ""
    (tmp_path / ".rivulet").mkdir()
    assert "convention" in project_instructions()
