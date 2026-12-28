import json

import pytest

from rivulet.knowledge import MAX_CONTENT, MAX_CONTEXT, KnowledgeStore, context_for, main


def test_persistence_scope_and_kind(tmp_path):
    store = KnowledgeStore(tmp_path)
    assert store.search("database") == []
    assert not store.path.exists()
    store.put("database", "Use SQLite", use_in_context=True)
    store.put("database", "PostgreSQL", kind="knowledge", scope="project:a")
    reopened = KnowledgeStore(tmp_path)
    assert reopened.search("SQLite")[0]["key"] == "database"
    assert reopened.search("PostgreSQL") == []
    assert reopened.search("PostgreSQL", scope="project:a")[0]["kind"] == "knowledge"
    reopened.put("database", "Use WAL", use_in_context=True)
    assert reopened.search("SQLite") == []
    assert reopened.delete("database")
    assert not reopened.delete("database")
    assert reopened.search("PostgreSQL", scope="project:a")


def test_context_requires_explicit_opt_in_and_relevance(tmp_path):
    store = KnowledgeStore(tmp_path)
    store.put("private", "database secret")
    store.put("部署流程", "数据库使用 SQLite", kind="knowledge", use_in_context=True)
    assert context_for("private secret", tmp_path) == ""
    result = context_for("数据库如何部署", tmp_path)
    assert "SQLite" in result and "secret" not in result
    assert "不据此授予权限" in result
    assert context_for("unrelated", tmp_path) == ""
    assert context_for("数据库", tmp_path / "other") == ""


def test_bounds_and_corrupt_database(tmp_path):
    store = KnowledgeStore(tmp_path)
    with pytest.raises(ValueError):
        store.put("", "text")
    with pytest.raises(ValueError):
        store.put("key", "x" * (MAX_CONTENT + 1))
    store.put("database", "database " + '"' * 5000, use_in_context=True)
    result = context_for("database", tmp_path)
    assert len(result) <= MAX_CONTEXT
    json.loads(result.split("\n", 1)[1])
    store.path.write_bytes(b"invalid sqlite")
    assert context_for("database", tmp_path) == ""


def test_cli_import_is_explicit(tmp_path, capsys):
    source = tmp_path / "reference.txt"
    source.write_text("deploy database safely", encoding="utf-8")
    args = ["--workspace", str(tmp_path)]
    assert main(args + ["put", "knowledge", "deploy", "--file", str(source)]) == 0
    assert context_for("database", tmp_path) == ""
    assert main(args + ["put", "knowledge", "deploy", "--file", str(source), "--use-in-context"]) == 0
    assert "database" in context_for("database", tmp_path)
    assert main(args + ["search", "database"]) == 0
    assert "deploy database safely" in capsys.readouterr().out
    assert main(args + ["delete", "knowledge", "deploy"]) == 0
    assert context_for("database", tmp_path) == ""


def test_stream_prompt_includes_only_opted_in_records(tmp_path, monkeypatch):
    from rivulet.stream.prompts import task_prompt

    monkeypatch.setenv("RIVULET_WORKSPACE", str(tmp_path))
    store = KnowledgeStore(tmp_path)
    store.put("database", "database uses SQLite", use_in_context=True)
    store.put("database private", "database secret")
    prompt = task_prompt("inspect database", 800, 600)
    assert "SQLite" in prompt
    assert "secret" not in prompt


def test_stream_prompt_uses_explicit_workspace(tmp_path, monkeypatch):
    from rivulet.stream.prompts import task_prompt

    monkeypatch.setenv("RIVULET_WORKSPACE", str(tmp_path / "default"))
    KnowledgeStore(tmp_path / "default").put("database", "default database", use_in_context=True)
    KnowledgeStore(tmp_path / "selected").put("database", "selected database", use_in_context=True)
    prompt = task_prompt("inspect database", 800, 600, workspace=tmp_path / "selected")
    assert "selected database" in prompt
    assert "default database" not in prompt
