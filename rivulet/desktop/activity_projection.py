"""活动投影（契约 §4 ActivityProjection）。

把**既有** `ViewEvent` 流投影成「任务活动卡片」序列，供工作台渲染。

硬性约束（契约 §4）：
- 唯一输入是 `rivulet.desktop.models.ViewEvent`；**不新增平行事件源、不改数据库 schema**；
- `action` + `action.result` 归并为同一张卡片（结果回填原卡，不新增卡）；
- 重复观察（`frame*`）**聚合计数**，不逐帧刷屏；
- `action.rejected` / `task.error` / `parse.error` / `attachment.rejected` 一律成卡，**绝不吞掉**；
- 失败与拒绝**永不显示为成功**；**不生成任何进度百分比**；
- 每张卡片保留 `raw_event_ref` 与时间戳，可回溯到原始事件。

归并规则（由 D 定义并测试）：

| 事件 | 卡片 kind | 卡片 status | 说明 |
|---|---|---|---|
| `action` | `action` | `running` | 新建卡片，登记 action 键 |
| `action.result` | `action_result` | `done` / `failed` | **回填**同 action 的卡片；`ok=False` → 失败 |
| `action.rejected` | `action` | `rejected` | 回填或新建，绝不吞掉 |
| `frame*` | `observe` | `done` | 同任务只保留一张观察卡，`count` 递增 |
| `state` | `think` / `observe` | `done` | 同状态去重，避免刷屏 |
| `say` / `reflect` | `think` | `done` | 文本输出与反思 |
| `approval.requested` | `approval` | `running` | 等待审批，附明确原因 |
| `task.done` | `done` | `done` / `failed` | 终态 |
| `task.error` | `error` | `failed` | 终态异常 |
| `task.unverified` | `done` | `failed` | 未验证 ≠ 成功 |
| `task.stopped` | `done` | `rejected` | 已停止 ≠ 成功 |
| `parse.error` / `attachment.rejected` | `error` | `failed` / `rejected` | 解析/附件异常 |
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from rivulet.desktop.models import ViewEvent

# ── 契约常量 ────────────────────────────────────────────────────────────
KIND_OBSERVE = "observe"
KIND_THINK = "think"
KIND_ACTION = "action"
KIND_ACTION_RESULT = "action_result"
KIND_APPROVAL = "approval"
KIND_ERROR = "error"
KIND_DONE = "done"

KINDS: Tuple[str, ...] = (
    KIND_OBSERVE, KIND_THINK, KIND_ACTION, KIND_ACTION_RESULT,
    KIND_APPROVAL, KIND_ERROR, KIND_DONE,
)

STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_REJECTED = "rejected"

STATUSES: Tuple[str, ...] = (STATUS_RUNNING, STATUS_DONE, STATUS_FAILED, STATUS_REJECTED)

TERMINAL_STATUSES = frozenset({STATUS_DONE, STATUS_FAILED, STATUS_REJECTED})

#: 卡片状态 → 中文标签（工作台与导出一致）。
STATUS_LABEL: Dict[str, str] = {
    STATUS_RUNNING: "进行中",
    STATUS_DONE: "已完成",
    STATUS_FAILED: "失败",
    STATUS_REJECTED: "已拒绝",
}
#: 审批等待标签（琥珀点）。
APPROVAL_LABEL = "等待审批"

_SUMMARY_KEYS: Tuple[str, ...] = ("summary", "label", "title")
_DETAIL_KEYS: Tuple[str, ...] = ("detail", "reason", "message", "error", "note")


@dataclass(frozen=True)
class ActivityProjection:
    """一条活动卡片（契约 §4 冻结字段 + 可选展示扩展）。

    契约字段（前 8 个，名称/顺序/类型与契约一致）：
    `event_id, task_id, kind, summary, status, raw_event_ref, timestamp, action_id`。

    以下为可选扩展，全部带默认值，因此按契约 8 字段构造仍然合法：
    - `count`：同一张卡片聚合的事件次数（如重复观察帧数）；
    - `detail`：补充说明（失败原因、审批原因等）；
    - `status_label`：状态文案覆盖（仅用于「已停止 / 未经验证 / 已授权」等
      无法由四态状态准确表达的真实终态，**不用于伪造进度**）；
    - `last_event_ref`：最近一次并入本卡的事件 id（可回溯）。
    """

    event_id: str
    task_id: str
    kind: str
    summary: str
    status: str
    raw_event_ref: str
    timestamp: float
    action_id: str = ""
    count: int = 1
    detail: str = ""
    status_label: str = ""
    last_event_ref: str = ""

    # ── 展示派生属性 ────────────────────────────────────────────────
    @property
    def label(self) -> str:
        """卡片右侧状态文字。"""
        if self.status_label:
            return self.status_label
        if self.kind == KIND_APPROVAL and self.status == STATUS_RUNNING:
            return APPROVAL_LABEL
        return STATUS_LABEL.get(self.status, self.status)

    @property
    def display_summary(self) -> str:
        """卡片标题（聚合观察会带计数）。"""
        if self.kind == KIND_OBSERVE and self.count > 1:
            return f"{self.summary} · {self.count} 帧"
        return self.summary

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @property
    def traceable(self) -> bool:
        """是否保留可回溯的原始事件引用。"""
        return bool(self.raw_event_ref)


def _text(payload: Dict[str, object], keys: Sequence[str]) -> str:
    """按优先级取第一个非空字符串字段。"""
    if not isinstance(payload, dict):
        return ""
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return str(value)
    return ""


def _summary_for(ev: ViewEvent, extra: Sequence[str] = ()) -> str:
    """从事件负载提炼一句人类可读摘要（取不到就用事件类型兜底）。"""
    keys = tuple(extra) + _SUMMARY_KEYS
    text = _text(ev.payload, keys)
    if text:
        return text
    text = _text(ev.payload, ("raw", "action", "name"))
    if text:
        return text
    text = _text(ev.payload, _DETAIL_KEYS + ("text", "decision"))
    if text:
        return text
    return f"（{ev.type}）"


def _action_key(payload: Dict[str, object]) -> Tuple[str, ...]:
    """动作归并键：优先显式 action_id，其次 (step, name)，最后原始命令。"""
    explicit = _text(payload, ("action_id", "actionId", "id"))
    if explicit:
        return ("id", explicit)
    name = _text(payload, ("name",))
    if not name:
        name = _text(payload, ("action",))
    step = payload.get("step") if isinstance(payload, dict) else None
    if name:
        return ("sn", "" if step is None else str(step), name)
    raw = _text(payload, ("raw",))
    if raw:
        return ("raw", raw)
    return ("",)


class ActivityProjector:
    """把 `ViewEvent` 流增量投影为任务活动卡片。

    - 每个任务一张卡片列表，互不串流；
    - `ingest()` 返回本次受影响的卡片（便于视图增量刷新）；
    - 全部卡片保留 `raw_event_ref` 与时间戳，可回溯原始事件。
    """

    def __init__(self) -> None:
        self._cards: List[ActivityProjection] = []
        self._by_task: Dict[str, List[ActivityProjection]] = {}
        self._action_index: Dict[str, Dict[Tuple[str, ...], str]] = {}
        self._last_action: Dict[str, str] = {}
        self._frame_cards: Dict[str, str] = {}
        self._state_cards: Dict[str, Dict[str, str]] = {}
        self._approval_cards: Dict[str, str] = {}

    # ── 公共 API ─────────────────────────────────────────────────────
    def ingest(self, ev: ViewEvent) -> List[ActivityProjection]:
        """并入一个事件，返回受影响的卡片列表（空列表表示该事件不成卡）。"""
        if not isinstance(ev, ViewEvent):
            return []
        etype = str(ev.type or "")
        if etype == "action":
            return self._on_action(ev)
        if etype == "action.result":
            return self._on_action_result(ev)
        if etype == "action.rejected":
            return self._on_action_rejected(ev)
        if etype == "task.done":
            return self._on_task_done(ev)
        if etype == "task.error":
            return self._on_task_error(ev)
        if etype == "task.unverified":
            return self._on_task_unverified(ev)
        if etype == "task.stopped":
            return self._on_task_stopped(ev)
        if etype == "parse.error":
            return self._on_error(ev, "解析失败")
        if etype == "attachment.rejected":
            return self._on_error(ev, "附件被拒绝", status=STATUS_REJECTED)
        if etype in ("approval.requested", "permission.required"):
            return self._on_approval(ev)
        if etype == "state":
            return self._on_state(ev)
        if etype in ("say", "reflect"):
            return self._on_say(ev)
        if etype in ("task.submitted", "task.queued", "task.started"):
            return self._on_submitted(ev)
        if etype.startswith("frame"):
            return self._on_frame(ev)
        return []

    def cards(self, task_id: str = "") -> List[ActivityProjection]:
        """某任务的卡片列表；`task_id` 为空时返回全部任务（保持插入顺序）。"""
        if task_id:
            return list(self._by_task.get(task_id, []))
        return list(self._cards)

    def card_count(self, task_id: str = "") -> int:
        return len(self.cards(task_id))

    def latest(self, task_id: str = "") -> Optional[ActivityProjection]:
        cards = self.cards(task_id)
        return cards[-1] if cards else None

    def reset(self, task_id: Optional[str] = None) -> None:
        """清空投影（`task_id` 为空时清空全部）。"""
        if task_id is None:
            self._cards.clear()
            self._by_task.clear()
            self._action_index.clear()
            self._last_action.clear()
            self._frame_cards.clear()
            self._state_cards.clear()
            self._approval_cards.clear()
            return
        self._cards = [c for c in self._cards if c.task_id != task_id]
        self._by_task.pop(task_id, None)
        self._action_index.pop(task_id, None)
        self._last_action.pop(task_id, None)
        self._frame_cards.pop(task_id, None)
        self._state_cards.pop(task_id, None)
        self._approval_cards.pop(task_id, None)

    def export_text(self, task_id: str = "") -> str:
        """活动卡片导出文本（状态 + 摘要 + 失败原因），与界面展示一致。"""
        lines: List[str] = []
        for card in self.cards(task_id):
            line = f"{card.label} · {card.display_summary}"
            if card.detail:
                line += f" — {card.detail}"
            lines.append(line)
        return "\n".join(lines)

    # ── 内部：卡片维护 ────────────────────────────────────────────────
    def _append(self, task_id: str, card: ActivityProjection) -> ActivityProjection:
        self._cards.append(card)
        self._by_task.setdefault(task_id, []).append(card)
        return card

    def _update(self, task_id: str, card_id: str, **changes) -> Optional[ActivityProjection]:
        cards = self._by_task.get(task_id)
        if not cards:
            return None
        for index, card in enumerate(cards):
            if card.event_id == card_id:
                new = replace(card, **changes)
                cards[index] = new
                for g_index, glob in enumerate(self._cards):
                    if glob.event_id == card_id:
                        self._cards[g_index] = new
                        break
                return new
        return None

    def _last_running_action(self, task_id: str) -> Optional[str]:
        cards = self._by_task.get(task_id) or []
        for card in reversed(cards):
            if card.kind in (KIND_ACTION, KIND_ACTION_RESULT) and card.status == STATUS_RUNNING:
                return card.event_id
        return None

    def _pending_approval(self, task_id: str) -> Optional[str]:
        card_id = self._approval_cards.get(task_id)
        if not card_id:
            return None
        for card in self._by_task.get(task_id) or []:
            if card.event_id == card_id and card.status == STATUS_RUNNING:
                return card_id
        return None

    # ── 内部：各类事件处理 ───────────────────────────────────────────
    def _on_action(self, ev: ViewEvent) -> List[ActivityProjection]:
        task = ev.task_id or ""
        key = _action_key(ev.payload)
        card = self._append(task, ActivityProjection(
            event_id=ev.event_id,
            task_id=task,
            kind=KIND_ACTION,
            summary=_summary_for(ev),
            status=STATUS_RUNNING,
            raw_event_ref=ev.event_id,
            timestamp=ev.timestamp,
            action_id=_text(ev.payload, ("action_id", "actionId", "id")) or "|".join(key),
            detail=_text(ev.payload, _DETAIL_KEYS),
            last_event_ref=ev.event_id,
        ))
        self._action_index.setdefault(task, {})[key] = card.event_id
        self._last_action[task] = card.event_id
        # 审批门禁在动作真正落地时才算有结论。
        pending = self._pending_approval(task)
        if pending:
            self._update(task, pending, status=STATUS_DONE, status_label="已授权",
                         last_event_ref=ev.event_id)
        return [card]

    def _on_action_result(self, ev: ViewEvent) -> List[ActivityProjection]:
        task = ev.task_id or ""
        ok = bool(ev.payload.get("ok"))
        detail = _text(ev.payload, ("detail",)) or _text(ev.payload, _DETAIL_KEYS)
        key = _action_key(ev.payload)
        card_id = (self._action_index.get(task) or {}).get(key)
        if card_id is None:
            card_id = self._last_running_action(task)
        if card_id:
            card = self._update(task, card_id, kind=KIND_ACTION_RESULT,
                                 status=STATUS_DONE if ok else STATUS_FAILED,
                                 detail=detail, last_event_ref=ev.event_id)
            if card is not None:
                return [card]
        # 没有可归并的动作（例如补投的历史事件）→ 自成一张结果卡，绝不吞掉。
        card = self._append(task, ActivityProjection(
            event_id=ev.event_id,
            task_id=task,
            kind=KIND_ACTION_RESULT,
            summary=_summary_for(ev, ("action", "name")),
            status=STATUS_DONE if ok else STATUS_FAILED,
            raw_event_ref=ev.event_id,
            timestamp=ev.timestamp,
            action_id=_text(ev.payload, ("action_id", "actionId", "id")) or "|".join(key),
            detail=detail,
            last_event_ref=ev.event_id,
        ))
        return [card]

    def _on_action_rejected(self, ev: ViewEvent) -> List[ActivityProjection]:
        task = ev.task_id or ""
        reason = _text(ev.payload, ("reason", "detail", "message")) or "已拒绝执行"
        key = _action_key(ev.payload)
        card_id = (self._action_index.get(task) or {}).get(key)
        if card_id is None:
            card_id = self._last_running_action(task)
        if card_id:
            card = self._update(task, card_id, kind=KIND_ACTION, status=STATUS_REJECTED,
                                 detail=reason, last_event_ref=ev.event_id)
            if card is not None:
                pending = self._pending_approval(task)
                if pending:
                    self._update(task, pending, status=STATUS_REJECTED,
                                 status_label="已拒绝", last_event_ref=ev.event_id)
                return [card]
        card = self._append(task, ActivityProjection(
            event_id=ev.event_id,
            task_id=task,
            kind=KIND_ACTION,
            summary=_summary_for(ev, ("action", "name")) or reason,
            status=STATUS_REJECTED,
            raw_event_ref=ev.event_id,
            timestamp=ev.timestamp,
            action_id=_text(ev.payload, ("action_id", "actionId", "id")) or "|".join(key),
            detail=reason,
            last_event_ref=ev.event_id,
        ))
        return [card]

    def _on_task_done(self, ev: ViewEvent) -> List[ActivityProjection]:
        task = ev.task_id or ""
        payload_status = str(ev.payload.get("status") or "done")
        summary = _text(ev.payload, ("summary",)) or "任务已完成"
        failed = payload_status not in ("done", "ok", "success", "")
        card = self._append(task, ActivityProjection(
            event_id=ev.event_id,
            task_id=task,
            kind=KIND_ERROR if failed else KIND_DONE,
            summary=summary,
            status=STATUS_FAILED if failed else STATUS_DONE,
            raw_event_ref=ev.event_id,
            timestamp=ev.timestamp,
            detail=_text(ev.payload, _DETAIL_KEYS),
            last_event_ref=ev.event_id,
        ))
        return [card]

    def _on_task_error(self, ev: ViewEvent) -> List[ActivityProjection]:
        task = ev.task_id or ""
        card = self._append(task, ActivityProjection(
            event_id=ev.event_id,
            task_id=task,
            kind=KIND_ERROR,
            summary=_text(ev.payload, ("summary", "error", "reason")) or "任务出错",
            status=STATUS_FAILED,
            raw_event_ref=ev.event_id,
            timestamp=ev.timestamp,
            detail=_text(ev.payload, _DETAIL_KEYS),
            last_event_ref=ev.event_id,
        ))
        return [card]

    def _on_task_unverified(self, ev: ViewEvent) -> List[ActivityProjection]:
        task = ev.task_id or ""
        card = self._append(task, ActivityProjection(
            event_id=ev.event_id,
            task_id=task,
            kind=KIND_DONE,
            summary=_text(ev.payload, ("summary",)) or "任务结束但未经验证",
            status=STATUS_FAILED,
            raw_event_ref=ev.event_id,
            timestamp=ev.timestamp,
            status_label="未经验证",
            detail=_text(ev.payload, _DETAIL_KEYS),
            last_event_ref=ev.event_id,
        ))
        return [card]

    def _on_task_stopped(self, ev: ViewEvent) -> List[ActivityProjection]:
        task = ev.task_id or ""
        card = self._append(task, ActivityProjection(
            event_id=ev.event_id,
            task_id=task,
            kind=KIND_DONE,
            summary=_text(ev.payload, ("summary",)) or "任务已停止",
            status=STATUS_REJECTED,
            raw_event_ref=ev.event_id,
            timestamp=ev.timestamp,
            status_label="已停止",
            detail=_text(ev.payload, _DETAIL_KEYS),
            last_event_ref=ev.event_id,
        ))
        return [card]

    def _on_error(self, ev: ViewEvent, fallback: str,
                  status: str = STATUS_FAILED) -> List[ActivityProjection]:
        task = ev.task_id or ""
        card = self._append(task, ActivityProjection(
            event_id=ev.event_id,
            task_id=task,
            kind=KIND_ERROR,
            summary=_text(ev.payload, _SUMMARY_KEYS) or fallback,
            status=status,
            raw_event_ref=ev.event_id,
            timestamp=ev.timestamp,
            detail=_text(ev.payload, _DETAIL_KEYS),
            last_event_ref=ev.event_id,
        ))
        return [card]

    def _on_approval(self, ev: ViewEvent) -> List[ActivityProjection]:
        task = ev.task_id or ""
        target = _text(ev.payload, ("target", "action", "name"))
        reason = _text(ev.payload, ("reason", "risk", "detail", "message"))
        summary = "等待授权"
        if target:
            summary += f"：{target}"
        if reason:
            summary += f"（{reason}）"
        card_id = self._pending_approval(task)
        if card_id:
            card = self._update(task, card_id, summary=summary,
                                 detail=reason, last_event_ref=ev.event_id)
            if card is not None:
                return [card]
        card = self._append(task, ActivityProjection(
            event_id=ev.event_id,
            task_id=task,
            kind=KIND_APPROVAL,
            summary=summary,
            status=STATUS_RUNNING,
            raw_event_ref=ev.event_id,
            timestamp=ev.timestamp,
            detail=reason,
            last_event_ref=ev.event_id,
        ))
        self._approval_cards[task] = card.event_id
        return [card]

    def _on_state(self, ev: ViewEvent) -> List[ActivityProjection]:
        task = ev.task_id or ""
        state = str(ev.payload.get("state") or "")
        if state == "approval":
            return self._on_approval(ev)
        mapping = {
            "thinking": (KIND_THINK, "思考下一步"),
            "observing": (KIND_OBSERVE, "观察屏幕"),
        }
        if state not in mapping:
            return []
        kind, text = mapping[state]
        card_id = (self._state_cards.get(task) or {}).get(state)
        if card_id:
            card = self._update(task, card_id, kind=kind, summary=text,
                                 last_event_ref=ev.event_id)
            if card is not None:
                return [card]
        card = self._append(task, ActivityProjection(
            event_id=ev.event_id,
            task_id=task,
            kind=kind,
            summary=text,
            status=STATUS_DONE,
            raw_event_ref=ev.event_id,
            timestamp=ev.timestamp,
            last_event_ref=ev.event_id,
        ))
        self._state_cards.setdefault(task, {})[state] = card.event_id
        return [card]

    def _on_say(self, ev: ViewEvent) -> List[ActivityProjection]:
        task = ev.task_id or ""
        if ev.type == "reflect":
            summary = "反思：{0}".format(_text(ev.payload, ("decision", "text", "summary"))
                                        or ev.type)
        else:
            summary = _text(ev.payload, ("text", "summary")) or "输出"
        card = self._append(task, ActivityProjection(
            event_id=ev.event_id,
            task_id=task,
            kind=KIND_THINK,
            summary=summary,
            status=STATUS_DONE,
            raw_event_ref=ev.event_id,
            timestamp=ev.timestamp,
            detail=_text(ev.payload, _DETAIL_KEYS),
            last_event_ref=ev.event_id,
        ))
        return [card]

    def _on_submitted(self, ev: ViewEvent) -> List[ActivityProjection]:
        task = ev.task_id or ""
        card = self._append(task, ActivityProjection(
            event_id=ev.event_id,
            task_id=task,
            kind=KIND_OBSERVE,
            summary=_text(ev.payload, ("summary", "text")) or "任务已提交",
            status=STATUS_DONE,
            raw_event_ref=ev.event_id,
            timestamp=ev.timestamp,
            detail=_text(ev.payload, _DETAIL_KEYS),
            last_event_ref=ev.event_id,
        ))
        return [card]

    def _on_frame(self, ev: ViewEvent) -> List[ActivityProjection]:
        task = ev.task_id or ""
        width = ev.payload.get("width")
        height = ev.payload.get("height")
        detail = f"{width}x{height}" if width and height else ""
        card_id = self._frame_cards.get(task)
        if card_id:
            for card in self._by_task.get(task) or []:
                if card.event_id == card_id:
                    new = self._update(task, card_id, count=card.count + 1,
                                        detail=detail or card.detail,
                                        last_event_ref=ev.event_id)
                    if new is not None:
                        return [new]
        card = self._append(task, ActivityProjection(
            event_id=ev.event_id,
            task_id=task,
            kind=KIND_OBSERVE,
            summary="读取屏幕画面",
            status=STATUS_DONE,
            raw_event_ref=ev.event_id,
            timestamp=ev.timestamp,
            count=1,
            detail=detail,
            last_event_ref=ev.event_id,
        ))
        self._frame_cards[task] = card.event_id
        return [card]


def project_events(events: Iterable[ViewEvent]) -> List[ActivityProjection]:
    """便捷函数：把一批事件投影成卡片列表（测试与离屏渲染使用）。"""
    projector = ActivityProjector()
    for ev in events:
        projector.ingest(ev)
    return projector.cards()
