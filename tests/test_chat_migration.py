"""V4.1 persistent chat request and migration regressions (offline only)."""
from __future__ import annotations

import sqlite3
import hashlib

import pytest

from rivulet.core import LLMResponse
from rivulet.desktop.chat import ChatService, ChatStore


def test_legacy_upgrade_preserves_messages_and_is_repeatable(tmp_path):
    path = tmp_path / "chat.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE projects(id TEXT PRIMARY KEY,name TEXT NOT NULL,created REAL NOT NULL);
            CREATE TABLE conversations(id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id),title TEXT NOT NULL,model_id TEXT NOT NULL,updated REAL NOT NULL);
            CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT,conversation_id TEXT NOT NULL REFERENCES conversations(id),role TEXT NOT NULL,content TEXT NOT NULL,created REAL NOT NULL);
            INSERT INTO projects VALUES('default','默认项目',1);
            INSERT INTO conversations VALUES('c1','default','旧对话','default/old',2);
            INSERT INTO messages VALUES(7,'c1','user','旧问题',3);
            INSERT INTO messages VALUES(8,'c1','assistant','旧回答',4);
        """)
    store = ChatStore(path)
    assert store.messages("c1") == [("user", "旧问题"), ("assistant", "旧回答")]
    assert store.history("c1") == store.messages("c1")
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == ChatStore.SCHEMA_VERSION
        assert db.execute("SELECT id,status FROM messages ORDER BY id").fetchall() == [(7, "completed"), (8, "completed")]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    ChatStore(path)
    assert len(list(tmp_path.glob("chat.sqlite3.v0-*.bak"))) == 1


def test_failed_retry_reuses_user_message_without_repeating_context(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "default/fake")
    seen = []

    class Fake:
        def stream(self, messages, on_token=None, interrupt_event=None):
            seen.append(messages)
            if len(seen) == 2:
                return LLMResponse(error="timeout", stop_reason="error")
            return LLMResponse(content=f"answer {len(seen)}", stop_reason="stop")

    service = ChatService(store, client_factory=lambda _: Fake())
    assert service.reply(cid, "one", "default/fake") == "answer 1"
    with pytest.raises(RuntimeError):
        service.reply(cid, "two", "default/fake")
    failed_user_id = store.last_user_message_id(cid)
    assert service.retry(cid, failed_user_id, "default/fake") == "answer 3"
    assert service.reply(cid, "three", "default/fake") == "answer 4"
    assert seen[2] == seen[1]
    assert seen[3] == [
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "answer 1"},
        {"role": "user", "content": "two"},
        {"role": "assistant", "content": "answer 3"},
        {"role": "user", "content": "three"},
    ]
    assert len([role for role, text in store.messages(cid) if role == "user"]) == 3


def test_cancelled_partial_is_not_added_to_history(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    cid = store.create_conversation("default", "default/fake")

    class Fake:
        def stream(self, messages, on_token=None, interrupt_event=None):
            interrupt_event.set()
            return LLMResponse(content="partial", stop_reason="interrupted")

    service = ChatService(store, client_factory=lambda _: Fake())
    with pytest.raises(RuntimeError):
        service.reply(cid, "hello", "default/fake")
    assert store.history(cid) == []
    assert store.requests(cid)[0]["status"] == "cancelled"


def test_migration_failure_keeps_original_database(tmp_path, monkeypatch):
    path = tmp_path / "chat.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,conversation_id TEXT,role TEXT,content TEXT,created REAL)")
        db.execute("INSERT INTO messages VALUES(1,'old','user','unchanged',1)")
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(ChatStore, "_upgrade_v0", lambda self, db: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        ChatStore(path)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert len(list(tmp_path.glob("chat.sqlite3.v0-*.bak"))) == 1


def test_active_request_blocks_delete_and_move_at_store_boundary(tmp_path):
    store = ChatStore(tmp_path / "chat.sqlite3")
    source = store.create_project("same")
    target = store.create_project("same")
    cid = store.create_conversation(source, "default/fake")
    rid, uid = store.begin_request(cid, "question", "default/fake")
    with pytest.raises(ValueError, match="正在生成"):
        store.move_conversation(cid, target)
    with pytest.raises(ValueError, match="正在生成"):
        store.delete_conversation(cid)
    with pytest.raises(ValueError, match="正在生成"):
        store.delete_project(source)
    assert store.finish_request(rid, "failed", error_message="timeout")
    assert not store.finish_request(rid, "completed", "late answer")
    store.move_conversation(cid, target)
    assert store.conversations(target)[0][0] == cid
    with pytest.raises(ValueError, match="不存在"):
        store.move_conversation(cid, "missing")
    with pytest.raises(ValueError, match="不能删除"):
        store.delete_project("default")


def test_restart_marks_unfinished_request_interrupted(tmp_path):
    """模拟真实重启：由子进程写入活跃请求后硬退出（所有者进程已死亡），父进程重开才恢复。"""
    import json
    import os
    import subprocess
    import sys

    path = tmp_path / "chat.sqlite3"
    code = (
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "from rivulet.desktop.chat import ChatStore\n"
        "s = ChatStore(Path(sys.argv[1]))\n"
        "cid = s.create_conversation('default', 'default/fake')\n"
        "rid, _ = s.begin_request(cid, 'question', 'default/fake')\n"
        "s.mark_streaming(rid)\n"
        "Path(sys.argv[2]).write_text(json.dumps({'cid': cid, 'rid': rid}), encoding='utf-8')\n"
        "os._exit(0)\n"
    )
    info_file = tmp_path / "child_info.json"
    proc = subprocess.run([sys.executable, "-c", code, str(path), str(info_file)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=30)
    assert proc.returncode == 0, proc.stderr
    ids = json.loads(info_file.read_text(encoding="utf-8"))
    reopened = ChatStore(path)
    cid, rid = ids["cid"], ids["rid"]
    assert reopened.requests(cid)[0]["status"] == "interrupted"
    assert not reopened.mark_streaming(rid)
    assert not reopened.finish_request(rid, "completed", "late")
    assert reopened.history(cid) == []
