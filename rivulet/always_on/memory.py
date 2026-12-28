"""V3 Memory：SQLite 索引 + FTS5（不可用则确定性关键词查询），无向量库（第07章）。

类别 USER_RULE / TASK_SUMMARY / EVIDENCE / PREFERENCE；用户规则仅由显式用户
命令写入；模型生成摘要标记 untrusted；检索按 task/scope、权限、有效期过滤，
最多 12 条、8000 字符；记忆不能赋权。
"""
from __future__ import annotations

from typing import Optional

from rivulet.always_on import contracts as c
from rivulet.always_on.store import V3Store

USER_RULE = "USER_RULE"
TASK_SUMMARY = "TASK_SUMMARY"
EVIDENCE = "EVIDENCE"
PREFERENCE = "PREFERENCE"
MAX_ITEMS = 12
MAX_CHARS = 8000


class MemoryService:
    def __init__(self, store: V3Store):
        self.store = store
        self.fts5_available = False
        try:
            with store._lock:
                store._conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS v3_memory_fts "
                                    "USING fts5(content, content_id UNINDEXED)")
            self.fts5_available = True
        except Exception:
            self.fts5_available = False

    def add_user_rule(self, *, content: str, scope: str, owner_id: str = "user",
                      provenance: Optional[dict] = None, expires_at: str = "") -> dict:
        return self.store.upsert_memory(
            scope=scope, owner_id=owner_id, kind=USER_RULE, content=content,
            provenance={"source": "explicit_user_command", **(provenance or {})},
            trust="user", expires_at=expires_at)

    def add_untrusted_summary(self, *, content: str, scope: str,
                              owner_id: str = "model", provenance: Optional[dict] = None,
                              expires_at: str = "") -> dict:
        return self.store.upsert_memory(
            scope=scope, owner_id=owner_id, kind=TASK_SUMMARY, content=content,
            provenance={"source": "model", **(provenance or {})},
            trust="untrusted", expires_at=expires_at)

    def add_evidence(self, *, content: str, scope: str, content_ref: str = "",
                     provenance: Optional[dict] = None, expires_at: str = "") -> dict:
        return self.store.upsert_memory(
            scope=scope, kind=EVIDENCE, content=content, content_ref=content_ref,
            provenance=provenance, trust="untrusted", expires_at=expires_at)

    def delete(self, memory_id: str, *, scope: str = "") -> bool:
        return self.store.delete_memory(memory_id, scope=scope)

    def recall(self, *, scope: str = "", task_id: str = "", query: str = "",
               now_iso: Optional[str] = None, max_chars: int = MAX_CHARS) -> dict:
        """按 scope/权限/有效期过滤，最多 12 条、8000 字符；记忆不赋权。"""
        effective_scope = scope or (f"task:{task_id}" if task_id else "")
        rows = self.store.search_memory(scope=effective_scope, query=query,
                                        now_iso=now_iso, limit=MAX_ITEMS)
        items: list = []
        total = 0
        for r in rows:
            content = r["content"]
            if total + len(content) > max_chars:
                content = content[:max(0, max_chars - total)]
            if not content:
                break
            items.append({"id": r["id"], "scope": r["scope"], "kind": r["kind"],
                          "content": content, "trust": r["trust"],
                          "provenance": r["provenance_json"],
                          "expires_at": r["expires_at"]})
            total += len(content)
        return {"items": items, "chars": total, "grants_permission": False,
                "fts5": self.fts5_available}
