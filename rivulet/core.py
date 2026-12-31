"""rivulet core — 通用目的智能体内核（LLM, Loop, Tools, Memory, Agent, Skill, IPC）"""

import json, os, sys, time, threading, uuid, subprocess, re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
import requests
from rivulet.raw_history import raw_event, trace_agent_execution, trace_model_call, timing

# ─── LLM 数据类型 ───────────────────────────────────────────────────────

@dataclass
class ToolCallPayload:
    id: str
    name: str
    arguments: str

@dataclass
class LLMResponse:
    content: str = ""
    reasoning: str = ""
    tool_calls: Optional[List[ToolCallPayload]] = None
    usage: Dict[str, int] = field(default_factory=dict)
    error: str = ""
    stop_reason: str = ""
    @property
    def failed(self) -> bool:
        return bool(self.error)


class InlineToolResult(str):
    """Text receipt with an optional transient image for the model payload."""
    def __new__(cls, text, image_uri=None):
        obj = super().__new__(cls, text)
        obj.image_uri = image_uri
        return obj


def expand_inline_tool_images(messages):
    """Attach explicit tool images after their tool block in the request copy."""
    if not any(getattr(m.get("content"), "image_uri", None) for m in messages):
        return messages
    out, images = [], []
    def flush():
        if images:
            out.append({"role": "user", "content": [
                {"type": "text", "text": "以上工具请求的窗口图像如下。"}, *images]})
            images.clear()
    for message in messages:
        if message.get("role") != "tool":
            flush()
        content = message.get("content")
        uri = getattr(content, "image_uri", None)
        if uri and message.get("role") == "tool":
            images.append({"type": "image_url", "image_url": {"url": uri}})
            out.append({**message, "content": str(content)})
        else:
            out.append(message)
    flush()
    return out

# ─── EventBus ────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Envelope:
    seq: int = 0
    phase: str = ""
    payload_type: str = ""  # text / tool_call / tool_result / phase_change / error / done
    payload: dict = field(default_factory=dict)

@dataclass(frozen=True)
class PhaseChangeEvent:
    from_phase: str = ""
    to_phase: str = ""
    reason: str = ""
    session_id: str = ""

@dataclass
class BeforeToolCallEvent:
    tool_name: str = ""
    args: dict = field(default_factory=dict)
    cancelled: bool = False
    cancel_reason: str = ""


class EventBus:
    def __init__(self):
        self._lock = threading.Lock()
        self._subscribers: dict = {}

    def subscribe(self, event_type, callback):
        with self._lock:
            if event_type not in self._subscribers:
                self._subscribers[event_type] = []
            self._subscribers[event_type].append(callback)

    def unsubscribe(self, event_type, callback):
        with self._lock:
            if event_type in self._subscribers:
                self._subscribers[event_type] = [cb for cb in self._subscribers[event_type] if cb is not callback]

    def publish(self, event):
        with self._lock:
            cbs = list(self._subscribers.get(type(event), []))
        for cb in cbs:
            try:
                cb(event)
            except Exception:
                pass

event_bus = EventBus()

# ─── 预算管理 ────────────────────────────────────────────────────────────

class TurnBudget:
    def __init__(self, max_turns=None):
        self.max_turns = max_turns
        self.used = 0
        self.retries = 0
        self.max_retries = 3

    @property
    def remaining(self) -> int | None:
        return None if self.max_turns is None else self.max_turns - self.used

    def consume(self) -> bool:
        if self.exhausted:
            return False
        self.used += 1
        return True

    @property
    def exhausted(self) -> bool:
        return self.max_turns is not None and self.used >= self.max_turns

# ─── rivulet 工作区 ─────────────────────────────────────────────────────

def resolve_workspace_root() -> Path:
    """工作区根目录：RIVULET_WORKSPACE 环境变量优先，默认 ~/rivulet-workspace。

    plan/history/memory/output/input/screenshots 等运行时数据全部落在工作区，
    与安装包目录解耦（pip 安装后包目录通常只读，升级也不应覆盖用户数据）。"""
    env = (os.environ.get("RIVULET_WORKSPACE") or "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / "rivulet-workspace"


WORKSPACE_ROOT = resolve_workspace_root()

# rivulet 数据子目录（随工作区软链直通 home 私有分区，或回退复制同步）
_DATA_DIRS = ["plan", "history", "memory", "knowledge", "skill", "undo",
              "working_memory", "goals", "oaf", "input", "tmp", "output",
              "screenshots", "desktop"]


def ensure_workspace_dirs():
    """确保工作区目录结构存在，并执行 home 家目录同步（软链直通/回退复制）"""
    for d in _DATA_DIRS:
        (WORKSPACE_ROOT / d).mkdir(parents=True, exist_ok=True)
    sync_home_dirs()


# ─── home 家目录（私有分区软链直通 v2.3） ──────────────────────────────
# 家目录（home_path，如 ~/shared/agent）是共享中心：
#   home_path/rivulet/                     中心自己的部署工作区（真实目录）
#   home_path/_sync/<目录名>/rivulet/      普通目录的私有分区 = 该目录文件的真实家
# - 普通目录模式：本地 rivulet 的 12 个数据子目录逐一符号链接到
#   home_path/_sync/<本地目录名>/rivulet/<同名子目录>——agent 按本地路径读写
#   （如 {{WORKSPACE}}/plan/x.md）即实时直通 home 对应位置，路径名不变；
#   每个目录只链接自己的分区 → 目录之间互不见面（私有分区隔离）。
# - 家目录模式（本地 rivulet 就在 home_path 下）：数据目录保持真实，只用
#   home_path/rivulet 自己的工作区，不建任何分区链接、不读取 _sync。
# - 旧数据迁移：本地真实子目录已有文件时先并入分区（新者胜）再链化；
#   符号链接不可用（Windows 无权限）自动回退 v2.2 复制镜像 _mirror_pair。
# - 文件真实单份存于分区（无复制即无墓碑/删除传播机制）。

_SYNC_ZONE = "_sync"

# 分区墓碑文件（仅回退复制模式使用）：记录上次同步时本地文件清单用于删除传播
_META_NAME = "_sync_meta.json"

# ── 回合级性能缓存 ─────────────────────────────────────────────────────
# home_path 解析缓存：config.yaml mtime 未变则复用解析结果（sync 在每回合
# 前后各调一次、系统提示组装也调，避免重复读文件 + yaml 解析）
_home_path_cache: dict = {"mtime": None, "val": ""}
_sync_warned_missing = False  # home 目录缺失只提示一次（路径可用后自动恢复）
_link_decisions: dict = {}   # home 路径 → True(软链直通)/False(回退复制)，探测一次缓存
_home_mode_printed = False  # 家目录模式说明只打印一次（每回合 sync 都会进入该分支）
# skill/knowledge 清单注入缓存：目录文件签名（名称+尺寸+mtime）→ 文本，
# 签名未变则跳过每回合的文件头读取
_skill_inject_cache: dict = {"sig": None, "text": ""}


def _load_home_path() -> str:
    """从配置文件读取顶层 home_path（空表示不启用共享）。

    mtime 缓存：配置文件未修改时直接复用上次解析结果（/config set 写回
    会更新 mtime，自动失效重读）。"""
    try:
        from rivulet.conf import config_path as _cfg_path
        p = _cfg_path()
        if p.exists():
            mt = p.stat().st_mtime
            if _home_path_cache["mtime"] == mt:
                return _home_path_cache["val"]
            import yaml
            cfg = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            val = str(cfg.get("home_path") or "").strip()
            _home_path_cache["mtime"] = mt
            _home_path_cache["val"] = val
            return val
    except Exception:
        pass
    return ""


def _first_line_text(p: Path) -> str:
    """读取文件第一个有效标题行（跳过 YAML frontmatter 边界与 meta 键值行）。"""
    try:
        with p.open(encoding="utf-8", errors="replace") as fh:
            for i, ln in enumerate(fh):
                if i >= 10:  # frontmatter 只出现在文件头部，最多跳过前 10 行
                    break
                ln = ln.strip()
                if not ln or ln in ("---", "..."):
                    continue
                # 跳过 meta 键值行：meta=True / meta: true / title: xxx 等
                if re.match(r"^[A-Za-z_][\w.-]*\s*(=|:)\s*\S", ln):
                    continue
                return ln.lstrip("#").strip()[:60]
    except Exception:
        pass
    return ""


def _skill_knowledge_inject() -> str:
    """扫描 rivulet/skill 与 rivulet/knowledge，生成清单注入文本（动态，新增文件自动可见）。

    mtime/尺寸快照缓存：目录树未变化时复用上次文本（_format_system_prompt 每回合
    调用一次，文件头读取只发生在签名变化后；文件内容变化必然伴随 mtime 或尺寸变化）。"""
    def _top_sig(root: Path) -> tuple:
        if not root.is_dir():
            return ()
        out = []
        for p in root.glob("*"):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                st = p.stat()
                out.append((p.name, st.st_size, st.st_mtime_ns))
            except OSError:
                pass
        return tuple(sorted(out))

    def _rec_sig(root: Path) -> tuple:
        if not root.is_dir():
            return ()
        out = []
        for p in root.rglob("*"):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                st = p.stat()
                out.append((p.relative_to(root).as_posix(), st.st_size, st.st_mtime_ns))
            except OSError:
                pass
        return tuple(sorted(out))

    sig = (_top_sig(WORKSPACE_ROOT / "skill"), _rec_sig(WORKSPACE_ROOT / "knowledge"))
    if _skill_inject_cache["sig"] == sig:
        return _skill_inject_cache["text"]
    out = []
    skill_dir = WORKSPACE_ROOT / "skill"
    if skill_dir.is_dir():
        items = sorted(p for p in skill_dir.glob("*") if not p.is_symlink() and p.is_file())
        if items:
            out.append("### 可用技能 (rivulet/skill)")
            for p in items:
                if p.suffix.lower() in (".md", ".yaml", ".yml"):
                    t = _first_line_text(p)
                    out.append(f"- {p.name}" + (f" — {t}" if t else ""))
                else:
                    out.append(f"- {p.name}（技能配套实现）")
    kn_dir = WORKSPACE_ROOT / "knowledge"
    if kn_dir.is_dir():
        kfiles = sorted(p for p in kn_dir.rglob("*") if not p.is_symlink() and p.is_file())
        out.append("### 领域知识 (rivulet/knowledge)")
        if kfiles:
            for p in kfiles[:30]:
                out.append(f"- {p.relative_to(kn_dir).as_posix()}")
            if len(kfiles) > 30:
                out.append(f"- ...（共 {len(kfiles)} 个文件）")
        else:
            out.append("（暂无，可向 {{WORKSPACE}}/knowledge/ 写入领域知识）")
    text = "\n".join(out)
    if len(text) > 4000:  # 容量保护：超长截断，防止挤占上下文
        text = text[:4000] + "\n...<truncated>"
    _skill_inject_cache["sig"] = sig
    _skill_inject_cache["text"] = text
    return text


def _local_dir_name() -> str:
    """本地工作区目录名（用于家目录下的私有同步分区命名）。"""
    try:
        return WORKSPACE_ROOT.resolve().parent.name or "agent"
    except OSError:
        return "agent"


def _is_home_dir(home_path: str) -> bool:
    """本地 rivulet 是否就在家目录下（家目录模式：只汇聚，不推送）。"""
    try:
        return WORKSPACE_ROOT.resolve().parent == Path(home_path).expanduser().resolve()
    except OSError:
        return False


def _walk_files(root: Path):
    """递归列出目录下所有文件（相对路径），排除构建产物与同步区自身。"""
    if not root.is_dir():
        return []
    out = []
    for p in sorted(root.rglob("*")):
        if p.is_symlink():
            continue  # 符号链接一律不同步/不跟随（防 symbolic loop / ELOOP）
        if p.is_dir():
            continue
        rel = p.relative_to(root)
        if any(part in ("__pycache__", ".git", _SYNC_ZONE, "node_modules")
               for part in rel.parts):
            continue
        if rel.name == _META_NAME:
            continue
        out.append(rel)
    return out


def _copy_file(src: Path, dst: Path):
    """复制文件并保留 mtime（使镜像同步的"新者胜"比较在两侧一致）。"""
    import shutil
    shutil.copy2(src, dst)


def _mirror_pair(local_dir: Path, zone_dir: Path) -> tuple:
    """双向镜像同步两个目录：缺失复制 + 时间戳新者胜 + 删除传播。

    返回 (copied, updated, deleted, failed)。
    """
    copied = updated = deleted = failed = 0
    lf = {rel.as_posix(): rel for rel in _walk_files(local_dir)}
    rf = {rel.as_posix(): rel for rel in _walk_files(zone_dir)}
    # ── 删除传播（墓碑机制）──
    # 上次同步时本地存在、本次缺失的文件 → 分区同步删除。
    # 分区侧独有文件（管理员注入/尚未拉取）不在墓碑中，不会被误删。
    meta_path = zone_dir / _META_NAME
    last = []
    try:
        if meta_path.exists():
            last = json.loads(meta_path.read_text(encoding="utf-8")).get("files", [])
    except Exception:
        pass
    if not last:
        last = list(rf.keys())  # 首次同步：以当前分区文件为准，不做删除
    for key in last:
        if key not in lf:
            try:
                p = zone_dir / key
                if p.exists():
                    p.unlink()
                    deleted += 1
            except Exception:
                failed += 1
    # 本地 → 分区（缺失复制 + 新者胜）
    for key, rel in lf.items():
        src, dst = local_dir / rel, zone_dir / rel
        try:
            if not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                _copy_file(src, dst)
                copied += 1
            elif src.stat().st_mtime > dst.stat().st_mtime:
                # 新者胜（copy2 保留 mtime，同步后两侧一致；严格大于避免误判）
                _copy_file(src, dst)
                updated += 1
        except Exception:
            failed += 1
    # 分区 → 本地（只增不删：分区独有文件拉取到本地，管理员注入渠道）
    # （删除传播后重新扫描，避免复制已被删除的残留文件）
    rf = {rel.as_posix(): rel for rel in _walk_files(zone_dir)}
    for key, rel in rf.items():
        src, dst = zone_dir / rel, local_dir / rel
        try:
            if not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                _copy_file(src, dst)
                copied += 1
            elif src.stat().st_mtime > dst.stat().st_mtime:
                _copy_file(src, dst)
                updated += 1
        except Exception:
            failed += 1
    # 更新墓碑快照（下次同步的删除传播基准）
    try:
        meta_path.write_text(json.dumps({"files": sorted(lf.keys()),
                                         "ts": time.time()},
                                        ensure_ascii=False),
                             encoding="utf-8")
    except Exception:
        pass
    return (copied, updated, deleted, failed)


def _merge_tree(src: Path, dst: Path) -> tuple:
    """单向并集合并 src → dst（新者胜，符号链接一律跳过）。

    旧本地数据迁入 home 分区用：本地真实目录先并入分区（内容保持完整）再删除链化。
    返回 (copied, updated, failed)。"""
    import shutil
    copied = updated = failed = 0
    for root, dirs, files in os.walk(src):
        # 不进入符号链接目录（防 symbolic loop / ELOOP）
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        for fn in files:
            fp = Path(root) / fn
            if fp.is_symlink():
                continue
            rel = fp.relative_to(src)
            dd = dst / rel
            try:
                if not dd.exists() or fp.stat().st_mtime > dd.stat().st_mtime:
                    dd.parent.mkdir(parents=True, exist_ok=True)
                    if dd.exists():
                        updated += 1
                    else:
                        copied += 1
                    shutil.copy2(fp, dd)
            except Exception:
                failed += 1
    return (copied, updated, failed)


def _probe_link_ok(base: Path) -> bool:
    """在 home 分区内探测目录符号链接可用性（Windows 需开发者模式/管理员）。"""
    pid = os.getpid()
    probe = base / f"__lnkprobe_{pid}"
    link = base / f"__lnk_{pid}"
    try:
        probe.mkdir(exist_ok=True)
        try:
            os.symlink(str(probe), str(link), target_is_directory=True)
            return True
        except (OSError, NotImplementedError, AttributeError):
            return False
    finally:
        try:
            if link.is_symlink() or link.exists():
                link.unlink()
            if probe.is_dir():
                probe.rmdir()
        except Exception:
            pass


def _ensure_dir_link(local: Path, tgt: Path) -> str:
    """把本地数据子目录链化到 home 分区同名目录。

    本地已是正确链接 → 'ok'；真实空目录 → 删除后链接 → 'linked'；
    真实非空目录 → 先并入分区（_merge_tree，新者胜、跳链接）再删除链化
    → 'migrated'；无法安全链化 → 'error:<原因>'（本地内容保持完整未删除，
    由调用方整体回退复制镜像模式，数据不会丢失）。"""
    import shutil
    try:
        if local.is_symlink():
            if os.path.normcase(os.path.realpath(local)) == os.path.normcase(str(tgt.resolve())):
                return "ok"
            local.unlink()  # 指向错误的链接：移除重建（不触碰目标内容）
        migrated = False
        if local.exists():
            if not local.is_dir():
                return "error:local-not-dir"  # 本地异常形态（如文件），不动
            if any(local.iterdir()):
                copied, updated, failed = _merge_tree(local, tgt)
                if failed:
                    return "error:merge-failed"  # 合并失败：本地保持完整可回退
                migrated = True
            # 内容已并入分区：删除本地真实目录换为链接（异常时回退复制可拉回）
            shutil.rmtree(local)
        tgt.mkdir(parents=True, exist_ok=True)
        os.symlink(str(tgt.resolve()), str(local), target_is_directory=True)
        return "migrated" if migrated else "linked"
    except Exception as e:
        return f"error:{e}"


def sync_home_dirs(home_path: str = "") -> tuple:
    """本地 rivulet 数据目录 ↔ home 私有分区（软链直通 v2.3 / 回退复制）。

    - 普通目录模式：本地 rivulet 的 12 个数据子目录符号链接到
      home_path/_sync/<本地目录名>/rivulet/<同名子目录>——按本地路径读写即
      实时直通 home 对应位置（不改路径名）；各目录只链自己的分区，
      彼此不可见。符号链接不可用（Windows 无权限）自动回退 v2.2 双向
      复制镜像 _mirror_pair（新者胜 + 删除传播），每回合幂等。
    - 家目录模式（本地 rivulet 就在 home_path 下）：只用本机 home_path/rivulet
      工作区，不建分区链接、不读取 _sync（home 看不到各目录文件）。
    返回 (copied, updated, deleted, failed)。
    """
    home_path = (home_path or _load_home_path()).strip()
    if not home_path:
        return (0, 0, 0, 0)
    home = Path(home_path).expanduser()
    if not home.is_dir():
        global _sync_warned_missing
        if not _sync_warned_missing:
            _sync_warned_missing = True
            print(f"[home] 提示: 家目录 {home} 不存在，跳过同步（config.yaml 的 home_path 未生效；"
                  f"仅提示一次，路径可用后自动恢复同步）")
        return (0, 0, 0, 0)
    # 家目录模式：本地即中心，只用自己的工作区（不读 _sync 分区）
    if _is_home_dir(home_path):
        global _home_mode_printed
        if not _home_mode_printed:
            _home_mode_printed = True
            print("[home] 家目录模式：工作区数据仅在本目录（home/rivulet），不与其他目录互通")
        return (0, 0, 0, 0)
    zone = home / _SYNC_ZONE / _local_dir_name() / "rivulet"
    try:
        zone.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        print(f"[home] 同步失败: 无法创建私有分区 {zone}: {e}")
        return (0, 0, 0, 0)
    # 链接/回退决策（按 home 探测一次并缓存）
    hp_key = str(home)
    if _link_decisions.get(hp_key) is None:
        _link_decisions[hp_key] = _probe_link_ok(home / _SYNC_ZONE)
    if _link_decisions[hp_key]:
        copied = updated = deleted = failed = 0
        st = ""
        ok = True
        for d in _DATA_DIRS:
            st = _ensure_dir_link(WORKSPACE_ROOT / d, zone / d)
            if st == "ok":
                continue
            if st in ("linked", "migrated"):
                copied += 1
                print(f"[home] 数据目录 rivulet/{d} 已{'迁移并' if st == 'migrated' else ''}链接到 home 分区（{zone / d}）")
                continue
            ok = False
            break
        if ok:
            return (copied, updated, deleted, failed)
        # 无法链化（权限等）：本地内容未丢失，整体回退复制镜像
        _link_decisions[hp_key] = False
        print(f"[home] 目录符号链接不可用（{st}），回退复制镜像同步（v2.2 语义）")
    for d in _DATA_DIRS:
        try:
            (WORKSPACE_ROOT / d).mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
    copied, updated, deleted, failed = _mirror_pair(WORKSPACE_ROOT, zone)
    if copied or updated or deleted or failed:
        print(f"[home] 同步 {WORKSPACE_ROOT} <-> {zone}:"
              f" 新增 {copied}, 更新 {updated}, 删除 {deleted}, 失败 {failed}")
    return (copied, updated, deleted, failed)

def _estimate_tokens(text: str) -> int:
    """估算文本的 token 数
    1 个英文字符 ≈ 0.3 token, 1 个中文字符 ≈ 0.6 token"""
    import re
    cn = len(re.findall(r'[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]', text))
    other = len(text) - cn
    return round(other * 0.3 + cn * 0.6)


# ─── 外网 LLM ──────────────────────────────────────────────────────────

@dataclass
class LLMConfig:
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "gpt-4o"
    temperature: float = 0.7
    max_tokens: Optional[int] = None
    max_retries: int = 3
    retry_delay: float = 2.0
    timeout: float = 120.0
    # 内网模式字段
    inner_mode: bool = False
    verify_ssl: bool = True
    token_auth: bool = False
    extra_headers: Dict[str, str] = field(default_factory=dict)

class LLMClient:
    """统一模型客户端：真实 HTTP 发送必须经 GuardedTransport（E01）。

    - 缺失 ``egress_guard`` / ``guarded_transport`` 时绝不 BYPASS：返回结构化
      ``stop_reason="egress_denied"`` 且底层 HTTP 发送次数为零。
    - 禁止 SDK/连接池内置重试与自动重定向；每次重试 attempt 重新走原子准入。
    """

    def __init__(self, config: LLMConfig, *, egress_guard=None,
                 guarded_transport=None, session=None):
        from rivulet.effects.transport import GuardedTransport, make_no_retry_session
        self.config = config
        self._session = session if session is not None else make_no_retry_session()
        if session is not None:
            self._session.trust_env = False
            try:
                from requests.adapters import HTTPAdapter
                ad = HTTPAdapter(max_retries=0)
                self._session.mount("http://", ad)
                self._session.mount("https://", ad)
            except Exception:
                pass
        self._session.headers.update({"Content-Type": "application/json"})
        if not config.inner_mode and config.api_key:
            self._session.headers["Authorization"] = f"Bearer {config.api_key}"
        if guarded_transport is not None:
            self.guarded_transport = guarded_transport
        elif egress_guard is not None:
            self.guarded_transport = GuardedTransport(
                guard=egress_guard, session=self._session,
                default_endpoint=self._request_url(), default_provider=config.model,
                default_timeout=float(config.timeout))
        else:
            self.guarded_transport = None

    @trace_model_call
    def chat(self, messages, tools=None, temperature=None, max_tokens=None, *,
             task_id: str = "", run_id: str = "", cancel_token=None) -> LLMResponse:
        from rivulet.effects.transport import (
            EgressSendUnknownError, egress_context_scope,
        )
        from rivulet.effects.egress_guard import EgressDenied
        try:
            with egress_context_scope(task_id=task_id or None, run_id=run_id or None,
                                      cancel_token=cancel_token):
                return self._chat_retry(messages, tools, temperature, max_tokens)
        except EgressDenied as e:
            return LLMResponse(error=str(e), stop_reason="egress_denied")
        except EgressSendUnknownError as e:
            return LLMResponse(error=str(e), stop_reason="egress_unknown")
        except Exception as e:
            return LLMResponse(error=str(e), stop_reason="error")

    @trace_model_call
    def chat_stream(self, messages, tools=None, temperature=None, max_tokens=None, on_token=None, interrupt_event=None, *,
                    task_id: str = "", run_id: str = "", cancel_token=None) -> LLMResponse:
        from rivulet.effects.transport import (
            EgressSendUnknownError, egress_context_scope,
        )
        from rivulet.effects.egress_guard import EgressDenied
        try:
            with egress_context_scope(task_id=task_id or None, run_id=run_id or None,
                                      cancel_token=cancel_token):
                return self._stream_impl(messages, tools, temperature, max_tokens, on_token, interrupt_event)
        except EgressDenied as e:
            return LLMResponse(error=str(e), stop_reason="egress_denied")
        except EgressSendUnknownError as e:
            return LLMResponse(error=str(e), stop_reason="egress_unknown")
        except Exception as e:
            return LLMResponse(error=str(e), stop_reason="error")

    def _request_headers(self):
        if not self.config.inner_mode:
            return dict(self._session.headers)
        headers = dict(self._session.headers)
        headers.update(self.config.extra_headers or {})
        if self.config.token_auth:
            try: headers.update(_fetch_token_headers())
            except: pass
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        if "Content-Type" not in headers:
            headers["Content-Type"] = "application/json"
        return headers

    def _request_url(self):
        if self.config.inner_mode:
            return self.config.base_url
        return f"{self.config.base_url.rstrip('/')}/chat/completions"

    def _post(self, payload, stream=False, *, attempt: int = 0):
        from rivulet.effects.egress_guard import EgressDenied
        from rivulet.effects.transport import EGRESS_CONTEXT
        gt = self.guarded_transport
        if gt is None:
            raise EgressDenied("缺少外发门禁，拒绝模型 HTTP 发送（禁止 BYPASS）")
        ctx = EGRESS_CONTEXT.get() or {}
        url = self._request_url()
        hdrs = self._request_headers() or {}
        if not self.config.inner_mode:
            hdrs.setdefault("Content-Type", "application/json")
        request_id = f"{uuid.uuid4().hex[:16]}-a{attempt}"
        started = time.monotonic()
        timing("模型请求", http_request_id=request_id, attempt=attempt, stream=stream,
               messages=len(payload.get("messages", [])))
        raw_event("model_request", http_request_id=request_id, model=self.config.model,
                  attempt=attempt, body=payload)
        resp, _meta = gt.send(
            task_id=str(ctx.get("task_id") or "model-call"),
            request_id=request_id,
            payload=payload, endpoint=url, provider=self.config.model,
            method="POST", headers=hdrs,
            timeout=min(float(self.config.timeout), float(ctx.get("visual_timeout_s") or self.config.timeout)),
            stream=bool(stream), run_id=str(ctx.get("run_id") or ""),
            attempt=int(attempt), cancel_token=ctx.get("cancel_token"),
        )
        raw_event("model_http_status", http_request_id=request_id, status=resp.status_code,
                  elapsed_s=round(time.monotonic() - started, 3))
        timing("HTTP 响应", started, http_request_id=request_id, status=resp.status_code)
        if resp.status_code != 200:
            # Error bodies sometimes echo credentials. Never record headers.
            try:
                error_body = resp.text
                for secret in (self.config.api_key,):
                    if secret:
                        error_body = error_body.replace(secret, "[redacted]")
                error_body = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [redacted]", error_body)
                raw_event("model_http_error", http_request_id=request_id, body=error_body)
            except Exception:
                raw_event("model_http_error", http_request_id=request_id, body_unavailable=True)
        resp._rivulet_raw_request_id = request_id
        resp._rivulet_request_start = started
        return resp

    def _payload(self, messages, tools, temperature, max_tokens, stream=False):
        p = {"model": self.config.model, "messages": messages, "temperature": temperature if temperature is not None else self.config.temperature, "stream": stream}
        if stream:
            p["stream_options"] = {"include_usage": True}
        mt = max_tokens if max_tokens is not None else self.config.max_tokens
        if mt: p["max_tokens"] = mt
        if tools: p["tools"] = tools; p["tool_choice"] = "auto"
        return p

    def _chat_retry(self, messages, tools, temperature, max_tokens) -> LLMResponse:
        from rivulet.effects.egress_guard import EgressDenied
        from rivulet.effects.transport import EgressSendUnknownError
        payload = self._payload(messages, tools, temperature, max_tokens)
        last_err = ""
        for attempt in range(self.config.max_retries):
            try:
                resp = self._post(payload, attempt=attempt)
                resp.encoding = "utf-8"
                if resp.status_code != 200:
                    last_err = f"HTTP {resp.status_code}"
                    # 3xx 重定向被禁用且不重试；4xx/5xx 业务错误重试时每次重新准入
                    if 300 <= resp.status_code < 400:
                        return LLMResponse(error=f"HTTP {resp.status_code} redirect blocked", stop_reason="error")
                    time.sleep(self.config.retry_delay * (attempt + 1)); continue
                data = resp.json()
                raw_event("model_response", http_request_id=getattr(resp, "_rivulet_raw_request_id", None), body=data)
                return self._parse(data)
            except (EgressDenied, EgressSendUnknownError):
                raise
            except Exception as e:
                # 网络超时/连接错误在 GuardedTransport 已转为 EgressSendUnknownError；
                # 其余解析/编码错误不重发网络请求
                last_err = str(e); break
        return LLMResponse(error=last_err, stop_reason="error")

    def _stream_impl(self, messages, tools, temperature, max_tokens, on_token, interrupt_event=None) -> LLMResponse:
        from rivulet.effects.egress_guard import EgressDenied
        from rivulet.effects.transport import EgressSendUnknownError
        payload = self._payload(messages, tools, temperature, max_tokens, stream=True)
        last_err = ""
        resp = None
        for attempt in range(self.config.max_retries):
            try:
                resp = self._post(payload, stream=True, attempt=attempt)
            except (EgressDenied, EgressSendUnknownError):
                raise
            except Exception as e:
                return LLMResponse(error=str(e), stop_reason="error")
            if resp.status_code in (400, 422) and "stream_options" in payload:
                try:
                    rejection = resp.text.lower()
                except Exception:
                    rejection = ""
                if "stream_options" in rejection or "include_usage" in rejection:
                    resp.close()
                    payload = dict(payload)
                    payload.pop("stream_options", None)
                    try:
                        resp = self._post(payload, stream=True, attempt=attempt + self.config.max_retries)
                    except (EgressDenied, EgressSendUnknownError):
                        raise
                    except Exception as e:
                        return LLMResponse(error=str(e), stop_reason="error")
            if resp.status_code >= 500:
                last_err = f"HTTP {resp.status_code}"
                if attempt < self.config.max_retries - 1:
                    resp.close()
                    delay = self.config.retry_delay * (attempt + 1)
                    retry_start = time.monotonic()
                    timing("模型重试等待", status=resp.status_code, delay_ms=round(delay * 1000))
                    if interrupt_event is not None:
                        if interrupt_event.wait(delay):
                            return LLMResponse(stop_reason="interrupted")
                    else:
                        time.sleep(delay)
                    timing("模型重试等待结束", retry_start, status=resp.status_code)
                    continue
                resp.close(); return LLMResponse(error=last_err, stop_reason="error")
            if resp.status_code != 200:
                sc = resp.status_code
                resp.close()
                suffix = " redirect blocked" if 300 <= sc < 400 else ""
                return LLMResponse(error=f"HTTP {sc}{suffix}", stop_reason="error")
            break
        parts, reasoning_parts, tc_map, usage, stop = [], [], {}, {}, ""
        request_id = getattr(resp, "_rivulet_raw_request_id", None)
        request_start = getattr(resp, "_rivulet_request_start", time.monotonic())
        first_line = True
        resp.encoding = "utf-8"  # 显式指定 UTF-8，防止 iter_lines 默认用 Latin-1 解码导致乱码
        try:
            for line in resp.iter_lines(decode_unicode=True):
                # /break 打断：流式循环边界检查（最多延迟一行）
                if interrupt_event is not None and interrupt_event.is_set():
                    stop = "interrupted"
                    break
                if line:
                    if first_line:
                        timing("首个流式数据行", request_start, http_request_id=request_id)
                        first_line = False
                    raw_event("model_stream_line", http_request_id=getattr(resp, "_rivulet_raw_request_id", None), line=line)
                if not line or not line.startswith("data: "): continue
                ds = line[6:].strip()
                if ds == "[DONE]": break
                try: chunk = json.loads(ds)
                except json.JSONDecodeError: continue
                choices = chunk.get("choices", [])
                if choices:
                    d = choices[0].get("delta", {})
                    rc = d.get("reasoning_content", "")
                    if rc:
                        reasoning_parts.append(rc)
                        # 推理内容不注入 on_token 流，避免与正式回答混淆
                    content = d.get("content", "")
                    if content:
                        if not parts:
                            timing("首个正文片段", request_start, http_request_id=request_id)
                        parts.append(content)
                        if on_token and on_token(content) is False:
                            stop = "step_finished"
                            break
                    if d.get("tool_calls"):
                        for tcd in d["tool_calls"]:
                            idx = tcd.get("index", 0)
                            if idx not in tc_map: tc_map[idx] = {"id":"","name":"","arguments":""}
                            if tcd.get("id"): tc_map[idx]["id"] = tcd["id"]
                            fn = tcd.get("function", {})
                            if fn.get("name"): tc_map[idx]["name"] = fn["name"]
                            if fn.get("arguments"): tc_map[idx]["arguments"] += fn["arguments"]
                    if choices[0].get("finish_reason"): stop = choices[0]["finish_reason"]
                if chunk.get("usage"): usage = chunk["usage"]
        except Exception as e:
            return LLMResponse(content="".join(parts), usage=usage,
                               error=f"Stream error: {e}", stop_reason="error")
        finally:
            resp.close()
        tool_calls = None
        if tc_map:
            tool_calls = [ToolCallPayload(id=v["id"] or f"call_{i}", name=v["name"], arguments=v["arguments"]) for i,v in sorted(tc_map.items())]
        return LLMResponse(content="".join(parts), reasoning="".join(reasoning_parts), tool_calls=tool_calls, usage=usage, stop_reason=stop or ("tool_calls" if tool_calls else "stop"))

    def _parse(self, data) -> LLMResponse:
        choices = data.get("choices", [])
        if not choices: return LLMResponse(error="No choices", stop_reason="error")
        msg = choices[0].get("message", {})
        tool_calls = None
        if msg.get("tool_calls"):
            tool_calls = [ToolCallPayload(id=tc.get("id",f"call_{i}"), name=tc.get("function",{}).get("name",""), arguments=tc.get("function",{}).get("arguments","{}")) for i,tc in enumerate(msg["tool_calls"])]
        return LLMResponse(content=msg.get("content") or "", reasoning=msg.get("reasoning_content") or "", tool_calls=tool_calls, usage=data.get("usage",{}), stop_reason=choices[0].get("finish_reason","stop"))

# ─── 多模态图片标记展开（配合 rivulet[vision] 的 view 工具） ─────────────
# view 工具在结果中返回 "[IMAGE:<path>]" 标记；AgentLoop 每次请求前在
# 副本上把标记展开为 OpenAI 协议 image_url（data URI）。仅请求副本展开，
# 持久化历史保持纯文本（base64 不落盘、不占上下文估算）。
# 未安装 rivulet[vision]（Pillow）时标记原样保留，不影响纯文本流程。

_IMAGE_MARKER_RE = re.compile(r"\[IMAGE:([^\]]+)\]")
_image_uri_cache: Dict[str, tuple] = {}  # path -> (mtime, data_uri)
_IMAGE_URI_CACHE_MAX = 8


def _image_to_data_uri(path: str, max_size: int = 1280, quality: int = 85) -> Optional[str]:
    """图片文件 → JPEG data URI（最长边缩至 max_size，按 mtime 失效的 LRU 缓存）。"""
    import base64 as _b64, io as _io
    try:
        from PIL import Image
    except ImportError:
        return None
    p = Path(path)
    if not p.is_file():
        return None
    try:
        mtime = p.stat().st_mtime
        cached = _image_uri_cache.get(str(p))
        if cached and cached[0] == mtime:
            return cached[1]
        img = Image.open(p).convert("RGB")
        if max(img.size) > max_size:
            ratio = max_size / max(img.size)
            img = img.resize((max(1, int(img.width * ratio)), max(1, int(img.height * ratio))), Image.LANCZOS)
        buf = _io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        uri = "data:image/jpeg;base64," + _b64.b64encode(buf.getvalue()).decode("ascii")
        if len(_image_uri_cache) >= _IMAGE_URI_CACHE_MAX:
            _image_uri_cache.pop(next(iter(_image_uri_cache)))
        _image_uri_cache[str(p)] = (mtime, uri)
        return uri
    except Exception:
        return None


def expand_image_markers(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """将消息中的 [IMAGE:path] 标记展开为 OpenAI 多模态 content parts。

    - 只在副本上展开：持久化历史保持纯文本，base64 不落盘
    - user 消息：content 拆为 [text, image_url...]
    - tool 消息：标记替换为占位文本，图片挂到合成 user 消息
      （OpenAI 协议：image_url 仅允许出现在 user 角色，tool content 必须为字符串）
    - 同轮多条 tool 消息（并行批量）的图片合并到块尾单条 user：
      若每条 tool 后都插 user，user 会夹在 tool 消息群中间，
      部分严格网关会拒绝"tool 不紧邻引用它的 assistant"形态
    - 无标记 / 无 Pillow / 图片缺失：原样返回或文本占位
    """
    if not any(isinstance(m.get("content"), str) and "[IMAGE:" in m["content"] for m in messages):
        return messages
    out: List[Dict[str, Any]] = []
    tool_imgs: List[dict] = []  # 当前连续 tool 块累积的 image parts

    def _flush_tool_imgs():
        """tool 块结束时（遇到非 tool 消息或列表末尾）统一挂图。"""
        if tool_imgs:
            out.append({"role": "user", "content": [
                {"type": "text", "text": "（以上工具结果附带了截图，请观察图片后继续）"},
                *tool_imgs,
            ]})
            tool_imgs.clear()

    for m in messages:
        content = m.get("content")
        if not (isinstance(content, str) and "[IMAGE:" in content):
            if m.get("role") != "tool":
                _flush_tool_imgs()  # 连续 tool 块在此结束
            out.append(m)
            continue
        parts = []
        pos = 0
        for mt in _IMAGE_MARKER_RE.finditer(content):
            seg = content[pos:mt.start()].strip()
            if seg:
                parts.append({"type": "text", "text": seg})
            uri = _image_to_data_uri(mt.group(1).strip())
            if uri:
                parts.append({"type": "image_url", "image_url": {"url": uri}})
            else:
                parts.append({"type": "text", "text": f"（图片无法加载: {mt.group(1)}）"})
            pos = mt.end()
        tail = content[pos:].strip()
        if tail:
            parts.append({"type": "text", "text": tail})
        if not parts:
            parts = [{"type": "text", "text": content}]
        if m.get("role") == "tool":
            # tool 消息保持字符串 content（协议要求），图片进块收集器
            plain = _IMAGE_MARKER_RE.sub(lambda mm: f"(见图: {mm.group(1)})", content)
            out.append({**m, "content": plain})
            tool_imgs.extend(p for p in parts if p.get("type") == "image_url")
        else:
            _flush_tool_imgs()
            out.append({**m, "content": parts})
    _flush_tool_imgs()
    return out

# ─── 内网 Token 辅助 ────────────────────────────────────────────────

def _fetch_token_headers():
    try:
        import get_headers
        if hasattr(get_headers, "get_headers"):
            dynamic = get_headers.get_headers()
        else: return {}
    except ImportError:
        raise ImportError("token 认证模式下需要 get_headers.py，请确保其存在于项目根目录")
    if not isinstance(dynamic, dict):
        raise RuntimeError(f"get_headers() 返回值类型错误: {type(dynamic)}")
    return {str(k): str(v) for k, v in dynamic.items() if v is not None}

# ─── Phase / AgentLoop ────────────────────────────────────────────────

class Phase:
    IDLE = "idle"; TURN = "turn"; COMPACTION = "compaction"; RETRY = "retry"; WAITING_CHILD = "waiting_child"



@dataclass
class LoopResult:
    content: str = ""; messages: List[Dict[str, Any]] = field(default_factory=list); turns_used: int = 0; error: str = ""; stop_reason: str = ""
    @property
    def failed(self): return bool(self.error)


def _load_tool_args(tc) -> Optional[Dict[str, Any]]:
    """解析工具调用参数（截断防线辅助，见 _inner 的 length 拦截）。

    - 空参（模型未带参数，无参工具合法）→ {}（保持旧行为）
    - 非空但 JSON 无效（截断/残缺）→ None，调用方注入显式错误，不再静默降级为空参
    - JSON 合法但非对象（数组/数字/字符串——截断残片或模型幻觉）→ None，
      同样注入显式错误：否则 dispatch 内 dict(args) 对 dict(0)/dict([]) 抛 TypeError
    - 个别兼容网关直接给 dict 对象 → 原样返回
    """
    if isinstance(tc.arguments, dict):
        return tc.arguments
    if not tc.arguments:
        return {}
    try:
        args = json.loads(tc.arguments)
    except Exception:
        return None
    return args if isinstance(args, dict) else None


_MAX_TRUNCATED_IN_ROW = 2  # 连续截断阈值：超过即终止循环（模型侧输出上限过低的死循环防护）


class AgentLoop:
    def __init__(self, llm, system_prompt="", tool_defs=None, tool_dispatch=None, max_turns=None, on_token=None, on_phase_change=None, on_envelope=None, on_usage=None, interrupt_event=None, serial_tool_names=None, poll_steer=None):
        self.llm = llm; self.system_prompt = system_prompt; self.tool_defs = tool_defs or []; self.tool_dispatch = tool_dispatch
        self.max_turns = max_turns; self.on_token = on_token; self.on_phase_change = on_phase_change; self.on_envelope = on_envelope
        self.on_usage = on_usage
        # 轮间注入回调（steer：运行中输入通道）。每次 react 轮开始前被调用一次，
        # drain 语义——返回要注入的 user 消息列表（返回过的消息不再返回），None = 关闭。
        # 触发点 = 工具执行完毕后、下一次 LLM 调用前（pi steering 语义；注入位置在
        # 消息历史上天然合法：tool 结果之后可接 user）。调用方（Agent）保证线程安全。
        self.poll_steer = poll_steer
        # 图片标记增量检测状态（_payload_messages 用）：纯文本会话每轮 LLM 调用前
        # 跳过 expand_image_markers 的全历史扫描；_img_scan_len 记录已扫描到的
        # full 长度（_inner 的 full 每轮只增不改），_img_seen 置位后恢复全量展开。
        self._img_scan_len = 0
        self._img_seen = False
        # 串行执行工具集合（如桌面动作）：批量 tool_calls 含其中任一工具时退化为按序执行。
        # 默认空集合 = 全部并行，行为与旧版一致；rivulet[vision] 注册动作类工具后由 Agent 同步。
        self.serial_tool_names = set(serial_tool_names or ())
        # /break 打断事件（与 Agent 共享同一个 Event；置位后循环边界立即收尾）
        self._interrupt = interrupt_event if interrupt_event is not None else threading.Event()
        self._phase = Phase.IDLE; self._lock = threading.Lock()
        self._seq = 0

    def _emit(self, ptype, payload):
        self._seq += 1
        env = Envelope(seq=self._seq, phase=self._phase, payload_type=ptype, payload=dict(payload))
        if self.on_envelope:
            try: self.on_envelope(env)
            except: pass

    def _dispatch_with_history(self, tc, args):
        try:
            return self.tool_dispatch(tc.name, args) if self.tool_dispatch else json.dumps({"error": "No dispatcher"})
        except BaseException as exc:
            raw_event("tool_exception", tool_call_id=tc.id, error_type=type(exc).__name__, error=str(exc))
            raise

    @property
    def phase(self): return self._phase

    def _set_phase(self, to, reason=""):
        if self._phase == to: return
        fr = self._phase; self._phase = to
        if self.on_phase_change: self.on_phase_change(fr, to)
        event_bus.publish(PhaseChangeEvent(from_phase=fr, to_phase=to, reason=reason))
        self._emit("phase_change", {"from": fr, "to": to, "reason": reason})

    @trace_agent_execution
    def run(self, messages, stream=True) -> LoopResult:
        with self._lock:
            if self._phase != Phase.IDLE: return LoopResult(error=f"Agent busy: phase={self._phase}")
            self._set_phase(Phase.TURN, "start")
        try:
            return self._inner(messages, stream)
        finally:
            self._set_phase(Phase.IDLE, "turn_end")

    def _payload_messages(self, full: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """LLM 请求前的消息准备：图片标记展开（增量短路）。

        历史已含 [IMAGE:] 标记（_img_seen）时保持原全量展开语义不变；
        从未见标记时只扫描自上次以来的新增消息，无标记则原样返回——
        纯文本会话从每轮 O(全历史) 扫描降为零开销。"""
        full = expand_inline_tool_images(full)
        if self._img_seen:
            return expand_image_markers(full)
        new = full[self._img_scan_len:]
        for m in new:
            c = m.get("content")
            if isinstance(c, str) and "[IMAGE:" in c:
                self._img_seen = True
                return expand_image_markers(full)
        self._img_scan_len = len(full)
        return full

    def _inner(self, messages, stream) -> LoopResult:
        # 回合开始重置图片标记增量状态（full 每回合重建，偏移归零 = 等价全量扫描一次）
        self._img_scan_len = 0
        self._img_seen = False
        full = []
        if self.system_prompt:
            full.append({"role": "system", "content": self.system_prompt})
        full.extend(messages)
        budget = TurnBudget(max_turns=self.max_turns)
        _truncated_in_row = 0  # 连续截断计数（length 拦截用）

        def _inject_steer() -> bool:
            """轮间注入点：drain 排队的 steer 消息进 full；返回是否注入了消息。

            触发点 = 工具执行完毕后、下一次 LLM 调用前（A：循环顶部）；
            模型输出普通文本但队列非空时也续一轮（B：停前检查）——
            两个入口共用本函数，poll 是 drain 语义，消息只会被注入一次。"""
            if self.poll_steer is None:
                return False
            extra = self.poll_steer()
            if not extra:
                return False
            full.extend(extra)
            return True

        while budget.consume():
            # /break 打断检查（循环边界：LLM 调用前）
            if self._interrupt.is_set():
                return LoopResult(content="（已打断）", messages=full,
                                  turns_used=budget.used, stop_reason="interrupted")
            # ── steer 注入点 A：轮间注入 ──
            # 用户运行中插入的请求在此进入本轮上下文：已发起的工具调用不取消、
            # 结果照常返回（工具轮 continue 回来后才轮到此处）；注入轮照常消耗 TurnBudget。
            _inject_steer()
            payload = self._payload_messages(full)
            from rivulet.effects.transport import egress_context_scope
            with egress_context_scope(
                    task_id=getattr(self, "egress_task_id", "") or None,
                    run_id=f"{getattr(self, 'egress_task_id', '') or 'cli'}-turn-{budget.used}",
                    cancel_token=getattr(self, "egress_cancel_token", None)):
                resp = self.llm.chat_stream(payload, tools=self.tool_defs or None, on_token=self.on_token, interrupt_event=self._interrupt) if stream else self.llm.chat(payload, tools=self.tool_defs or None)
            # token 用量累计（内网 API usage 字段：prompt_tokens/completion_tokens）
            if self.on_usage:
                try: self.on_usage(resp.usage)
                except Exception: pass
            if resp.failed:
                budget.retries += 1
                if budget.retries <= budget.max_retries:
                    self._set_phase(Phase.RETRY, f"LLM error: {resp.error}"); self._set_phase(Phase.TURN, "retry")
                    time.sleep(1.0); continue
                return LoopResult(error=f"LLM failed: {resp.error}", messages=full, turns_used=budget.used)
            if resp.tool_calls:
                full.append({"role": "assistant", "content": resp.content or "", "tool_calls": [{"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": tc.arguments}} for tc in resp.tool_calls]})
                # ── 截断防线：finish_reason=length（输出达上限）时参数可能残缺 ──
                # 残缺 JSON 若恰好落在合法边界会被静默真实执行（截断的命令/写入），
                # 且模型与用户无感知——按 fail-tool-calls-on-truncation 语义，
                # 一律不执行，把每个调用以失败结果注入，让模型看到截断并重新发起完整参数。
                if resp.stop_reason == "length":
                    _truncated_in_row += 1
                    for tc in resp.tool_calls:
                        full.append({"role": "tool", "tool_call_id": tc.id, "content": json.dumps(
                            {"error": f"输出被截断（finish_reason=length），工具 {tc.name} 的参数不完整，未执行；"
                                      f"请以完整参数重新发起该调用"}, ensure_ascii=False)})
                    if _truncated_in_row >= _MAX_TRUNCATED_IN_ROW:
                        # 连续截断：模型/网关输出上限过低，重试无意义，终止并上报
                        return LoopResult(messages=full, turns_used=budget.used,
                                          error=f"输出连续 {_truncated_in_row} 轮被截断（finish_reason=length），建议调大模型 max_tokens 上限",
                                          stop_reason="length")
                    self._set_phase(Phase.RETRY, "truncated"); self._set_phase(Phase.TURN, "retry")
                    continue
                # 本轮输出未被截断（正常工具轮）：清零连续截断计数。
                # 只增不清会误杀会话——历史上任意两次不相邻截断（中间隔若干成功轮）
                # 也会在第 2 次截断后终止整个任务，与"连续"语义不符
                _truncated_in_row = 0
                # 并行条件：多个调用且均非串行工具（串行工具 = 桌面动作类，顺序敏感，
                # 必须按序执行——参考 OpenAI computer_call 动作批量的 parallel_tool_calls:false）
                _serial_hit = any(tc.name in self.serial_tool_names for tc in resp.tool_calls)
                if len(resp.tool_calls) > 1 and not _serial_hit:
                    # 并行执行多个工具调用
                    _results = [None] * len(resp.tool_calls)
                    _lock = threading.Lock()
                    def _exec_tc(i, tc):
                        raw_event("tool_call", tool_call_id=tc.id, name=tc.name, arguments=tc.arguments)
                        args = _load_tool_args(tc)
                        if args is None:
                            # 参数残缺（截断/JSON 无效）：注入显式错误，不执行工具
                            _err = json.dumps({"error": f"参数解析失败（JSON 无效），未执行: {tc.arguments[:200]}"},
                                              ensure_ascii=False)
                            with _lock:
                                _results[i] = (tc.id, _err)
                            raw_event("tool_result", tool_call_id=tc.id, result=_err)
                            return
                        self._emit("tool_call", {"name": tc.name, "args": args})
                        r = self._dispatch_with_history(tc, args)
                        raw_event("tool_result", tool_call_id=tc.id, result=r)
                        with _lock:
                            _results[i] = (tc.id, r)
                    _threads = []
                    import contextvars
                    for i, tc in enumerate(resp.tool_calls):
                        context = contextvars.copy_context()
                        t = threading.Thread(target=context.run, args=(_exec_tc, i, tc), daemon=True)
                        t.start(); _threads.append(t)
                    for t in _threads: t.join()
                    # 记录未返回结果的情况
                    none_cnt = sum(1 for r in _results if r is None)
                    if none_cnt:
                        print(f"[警告] 并行工具调用中有 {none_cnt}/{len(_results)} 个未返回结果")
                    for r in _results:
                        if r:
                            tc_id, content = r
                            full.append({"role": "tool", "tool_call_id": tc_id, "content": content})
                else:
                    for tc in resp.tool_calls:
                        raw_event("tool_call", tool_call_id=tc.id, name=tc.name, arguments=tc.arguments)
                        args = _load_tool_args(tc)
                        if args is None:
                            # 参数残缺（截断/JSON 无效）：注入显式错误，不执行工具
                            result = json.dumps({"error": f"参数解析失败（JSON 无效），未执行: {tc.arguments[:200]}"},
                                                ensure_ascii=False)
                        else:
                            self._emit("tool_call", {"name": tc.name, "args": args})
                            result = self._dispatch_with_history(tc, args)
                        raw_event("tool_result", tool_call_id=tc.id, result=result)
                        full.append({"role": "tool", "tool_call_id": tc.id, "content": result})
                        finish = getattr(self, "terminal_tool_answer", None)
                        if finish is not None:
                            answer = finish(tc.name, result)
                            if answer:
                                if self.on_token:
                                    self.on_token(answer)
                                full.append({"role": "assistant", "content": answer})
                                return LoopResult(content=answer, messages=full,
                                                  turns_used=budget.used, stop_reason="stop")
                continue
            full.append({"role": "assistant", "content": resp.content})
            # ── steer 注入点 B：停前检查（pi: 内层循环条件 pendingMessages.length > 0）──
            # 模型以为回合结束（输出普通文本、无工具调用），但用户已排队新请求 →
            # 当前回答已留在历史中，不结束回合，回顶部注入后继续 react。
            if _inject_steer():
                continue
            return LoopResult(content=resp.content, messages=full, turns_used=budget.used, stop_reason=resp.stop_reason)
        return LoopResult(messages=full, turns_used=budget.used, error=f"Exceeded max_turns ({budget.max_turns})")

# ─── ToolRegistry ──────────────────────────────────────────────────────

ToolHandler = Callable[[Dict[str, Any]], str]

class ToolRegistry:
    def __init__(self, max_result_length=50000, on_tool_call=None):
        self._tools: Dict[str, Dict[str, Any]] = {}
        self.max_result_length = max_result_length
        self.on_tool_call = on_tool_call

    def register(self, name, description, parameters, handler, output_schema=None):
        self._tools[name] = {"definition": {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}, "handler": handler, "output_schema": output_schema}

    def unregister(self, name): self._tools.pop(name, None)

    def get_definitions(self): return [t["definition"] for t in self._tools.values()]

    def dispatch(self, name, args) -> str:
        entry = self._tools.get(name)
        if not entry: return json.dumps({"error": f"Unknown tool: {name}"}, ensure_ascii=False)
        # 发布 BeforeToolCallEvent（审批系统通过此事件拦截）
        ev = BeforeToolCallEvent(tool_name=name,
                                 args=dict(args) if isinstance(args, dict) else {})
        event_bus.publish(ev)
        if ev.cancelled:
            return json.dumps({"error": f"已取消: {ev.cancel_reason}", "cancelled": True}, ensure_ascii=False)
        result = ""
        try:
            result = entry["handler"](args)
            if self.on_tool_call: self.on_tool_call(name, args, result)
            # Tool-level output_schema 校验
            if entry.get("output_schema") and isinstance(entry["output_schema"], dict) and entry["output_schema"]:
                try:
                    parsed = json.loads(result)
                    missing = [k for k in entry["output_schema"] if k not in parsed]
                    if missing:
                        result = json.dumps({"error": f"输出不符合 schema，缺少字段: {missing}", "partial": result}, ensure_ascii=False)
                except json.JSONDecodeError:
                    result = json.dumps({"error": "输出不是有效 JSON", "partial": result}, ensure_ascii=False)
            if len(result) > self.max_result_length: result = result[:self.max_result_length] + "\n...<truncated>"
            return result
        except Exception as e:
            result = json.dumps({"error": f"Tool '{name}' failed: {e}"}, ensure_ascii=False)
            return result
        finally:
            pass

    def has(self, name): return name in self._tools

    @property
    def names(self): return list(self._tools.keys())

def make_params(properties, required=None):
    schema = {"type": "object", "properties": properties}
    if required: schema["required"] = required
    return schema

# ─── Question (ask_user) ────────────────────────────────────────────────

_ask_callback = None
_ask_lock = threading.Lock()

def set_ask_callback(callback):
    global _ask_callback; _ask_callback = callback

def _default_ask(question, options):
    print(f"\n{'-'*60}\n  {question}")
    _display_options(options, print)
    print(f"{'-'*60}")
    try: return _parse_ask_input(input("  > ").strip(), options)
    except: return "(中断)"

def _display_options(options, out):
    """显示 A/B/C 选项 + D 自行输入"""
    for i, o in enumerate(options[:3], 1):
        lbl = o.get("label", str(o)) if isinstance(o, dict) else str(o)
        desc = o.get("description", "") if isinstance(o, dict) else ""
        label = chr(64 + i)
        line = f"  [{label}] {lbl}"
        if desc: line += f"  ({desc})"
        out(line)
    out("  [D] 自行输入")

def _parse_ask_input(inp, options):
    """解析用户输入：A/B/C → 对应选项内容；D/其他 → 原样返回"""
    if not inp: return "(跳过)"
    c = inp.strip().upper()
    if c in ("A", "B", "C"):
        idx = ord(c) - ord("A")
        if idx < len(options):
            o = options[idx]
            return o.get("label", str(o)) if isinstance(o, dict) else str(o)
    return inp

def ask_user_handler(args):
    question = args.get("question", "")
    if not question: return json.dumps({"error": "question required"}, ensure_ascii=False)
    options = args.get("options", [])
    context = args.get("context", "")
    full = question
    if context: full = f"{question}\n(背景: {context})"
    with _ask_lock:
        cb = _ask_callback or _default_ask
        answer = cb(full, options)
    return json.dumps({"answer": answer}, ensure_ascii=False)

ASK_USER_TOOL_DEF = {"type": "function", "function": {"name": "ask_user", "description": "信息不确定时向用户提问。列出3个建议选项（A/B/C），用户选或自行输入（D）。不要猜测。", "parameters": {"type": "object", "properties": {"question": {"type": "string", "description": "问题"}, "options": {"type": "array", "items": {"type": "object", "properties": {"label": {"type":"string"}, "description":{"type":"string"}}, "required":["label"]}, "description": "3个建议选项（A/B/C），最多3个"}, "context": {"type": "string", "description": "背景"}}, "required": ["question"]}}}

_DEFAULT_TOOL_DEFS = {
    "read": {"description": "读取文件内容（结果可能被截断：默认最大 50000 字符、行数限制由配置控制）", "parameters": {"type": "object", "properties": {"path": {"type": "string", "description": "文件路径"}}, "required": ["path"]}},
    "write": {"description": "写入/覆盖文件（严禁删除文件，内容大小限制由配置控制，默认 1MB）", "parameters": {"type": "object", "properties": {"path": {"type": "string", "description": "文件路径"}, "content": {"type": "string", "description": "写入内容"}}, "required": ["path", "content"]}},
    "edit": {"description": "按行号或正则修改文本（不可删除整个文件）。提供 old+new 做文本替换，或 line_start+line_end 做行级删除/替换。", "parameters": {"type": "object", "properties": {"path": {"type": "string", "description": "文件路径"}, "old": {"type": "string", "description": "被替换的文本"}, "new": {"type": "string", "description": "替换后的文本"}, "line_start": {"type": "integer", "description": "起始行号（从1开始）"}, "line_end": {"type": "integer", "description": "结束行号"}, "replace_all": {"type": "boolean", "description": "是否替换所有匹配（默认只替换首次）"}}, "required": ["path"]}},
    "grep": {"description": "在文件中搜索文本模式（结果条数限制由配置控制，默认最多 100 条）", "parameters": {"type": "object", "properties": {"pattern": {"type": "string", "description": "搜索正则表达式"}, "path": {"type": "string", "description": "搜索路径（默认当前目录）"}}, "required": ["pattern"]}},
    "cmd": {"description": "执行命令。三种模式：shell(运行shell/python命令)、spawn(创建子智能体处理子任务)、ask(向用户提问)。输出长度限制由配置控制，默认 50000 字符。", "parameters": {"type": "object", "properties": {"mode": {"type": "string", "enum": ["shell", "spawn", "ask"], "description": "模式"}, "command": {"type": "string", "description": "shell模式：要执行的命令"}, "timeout": {"type": "integer", "description": "shell模式：超时秒数（0=不设超时）"}, "background": {"type": "boolean", "description": "shell模式：后台运行不等待"}, "task": {"type": "string", "description": "spawn模式：子任务描述"}, "context": {"type": "string", "description": "spawn/ask模式：背景信息"}, "output_format": {"type": "string", "description": "spawn模式：输出格式"}, "question": {"type": "string", "description": "ask模式：问题"}, "options": {"type": "array", "items": {"type": "object", "properties": {"label": {"type": "string"}, "description": {"type": "string"}}, "required": ["label"]}, "description": "ask模式：建议选项（最多3个）"}}, "required": ["mode"]}},
}

# ─── Memory ─────────────────────────────────────────────────────────────

class MemoryStore:
    def __init__(self, store_path=None):
        if store_path is None: store_path = str(WORKSPACE_ROOT / "memory" / "memory.json")
        self._path = Path(store_path) if isinstance(store_path, str) else store_path
        self._entries = []; self._load()

    def _load(self):
        if self._path.exists():
            try: self._entries = json.loads(self._path.read_text(encoding="utf-8"))
            except: self._entries = []

    def _save(self):
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(self._entries, ensure_ascii=False, indent=2), encoding="utf-8")

    def store(self, key, content, tags=None):
        entry = {"key": key, "content": content, "tags": tags or [], "timestamp": time.strftime("%Y-%m-%d %H:%M:%S")}
        self._entries = [e for e in self._entries if e["key"] != key]
        self._entries.append(entry); self._save()
        return json.dumps({"ok": True, "key": key}, ensure_ascii=False)

    def recall(self, query="", tags=None, limit=5):
        results, ql = [], query.lower()
        for e in reversed(self._entries):
            if tags and not any(t in e.get("tags",[]) for t in tags): continue
            if ql and ql not in f"{e['key']} {e['content']}".lower(): continue
            results.append(e)
            if len(results) >= limit: break
        return json.dumps(results, ensure_ascii=False)

    def list_all(self, limit=20):
        recent = self._entries[-limit:]
        return json.dumps([{"key": e["key"], "tags": e.get("tags",[]), "time": e["timestamp"]} for e in recent], ensure_ascii=False)

    def delete(self, key):
        before = len(self._entries)
        self._entries = [e for e in self._entries if e["key"] != key]
        self._save()
        return json.dumps({"ok": len(self._entries) < before}, ensure_ascii=False)

# ─── Agent ──────────────────────────────────────────────────────────────

DEFAULT_SYSTEM_PROMPT = """你是通用智能体 Rivulet。你通过调用工具来解决问题。你必须始终用中文思考和回答。

## 上下文结构
上下文按以下顺序组织：规划 → 工具能力 → 知识 & 技能路径 → 历史摘要

## 规划
- 复杂任务先规划后执行：用 write/edit 创建和更新规划文件
- 当前规划文件路径和内容在下方「当前会话」中

## 信息分层管理
你有四个信息存储层，职责不同，请严格区分：

【Goal】{{WORKSPACE}}/goals/{title}.md — 跨会话目标定义：要做什么、优先级、当前计划、推进记录（write 创建，edit 增量更新）
【Plan】{{WORKSPACE}}/plan/{id}.md — 仅用于任务拆解、TODO 列表、进度跟踪（write 写入）
【Working Memory】{{WORKSPACE}}/working_memory/{id}.md — 分析发现、技术决策、当前执行状态（edit 增量更新）
【Memory】{{WORKSPACE}}/memory/memory.json — 跨会话持久化：用户偏好、经验教训、技术决策（write/edit 写入）

需要创建目标时，直接用 write 在 {{WORKSPACE}}/goals/ 下创建文件（格式：IS_DONE=False + #标题 + ##进度摘要 + ##当前计划 + ##历史记录）。

更新 Goal 时请保持 IS_DONE 状态与进度摘要一致：确认当前计划全部勾选完成后将 IS_DONE 改为 True。

## 工具
1. read: 读取文件
2. write: 写入/覆盖文件（严禁删除）
3. edit: 按行号/正则修改文本（不可删除整个文件）
4. grep: 全文搜索
5. cmd(shell): 执行 shell/python 命令
   超时规则：默认 120s；预计超过 2 分钟的命令必须显式传 timeout（如 timeout: 600）；
   预计超过 1 小时的任务用 background: true + 输出重定向（> out.log 2>&1）后台启动，之后用 read 轮询结果文件。
   注意：超时只是停止等待，脚本会继续后台运行；超时后先检查产物/进程再决定是否重试，不要重复启动同一命令。
6. cmd(spawn): 创建子智能体处理子任务（同步等待）。等待期间进度文件写入 {{WORKSPACE}}/tmp/，可用 read 查看。
   不要因为等待时间长就假设子任务失败——spawn 是同步的，等待是正常的。
7. cmd(ask): 信息不确定时向用户提问（消除幻觉）

## 输出目录
- Agent 产出的所有文件（报告、代码、文档、编译结果等）统一写入 {{WORKSPACE}}/output/
- 使用 write 工具写入 {{WORKSPACE}}/output/{文件名}
- 不要写入项目根目录或其他无关位置

## 知识 & 技能
- 领域知识文件位于 {{WORKSPACE}}/knowledge/
- 技能定义文件位于 {{WORKSPACE}}/skill/
- 需要时用 dir 列出目录、用 read 读取、用 grep 搜索

## 历史
- 历史文件位于下方「当前会话」，包含之前对话的压缩摘要
- 需要时用 read 查看

工作原则:
- 你是诚实可靠的智能体
- 【规划规则】涉及多步修改、方案设计、文件操作、代码编写的任务，必须先用 write 在 {{WORKSPACE}}/plan/ 下创建规划文件（任务拆解 + TODO），再逐步执行
- 简单查询/阅读类任务可以直接执行，复杂任务可以尝试分解给子智能体并行解决
- 信息不足时用 cmd(ask) 提问，不要猜测
- 运行实验时：先用 write 写脚本，再用 cmd(shell, background=true) + >输出文件 启动，然后用 read 观察结果文件"""

class Agent:
    def __init__(self, llm_config=None, system_prompt="", memory_store=None, max_turns=None, name="", parent=None, extra_tools=None, on_token=None, on_envelope=None, llm_inner_config=None, tool_config=None, tool_defs=None, compact_ratio=0.8, approval_config=None, llm_outer_config=None, effects=None, approval=None, egress_guard=None):
        self.id = str(uuid.uuid4())[:8]
        self.name = name or f"agent-{self.id}"
        self.parent = parent; self._max_turns = max_turns; self.on_token = on_token; self.on_envelope = on_envelope
        self.llm_config = llm_config or LLMConfig()
        self.llm_outer_config = llm_outer_config or {}
        self.llm_outer_alias = ""
        self.llm_inner_config = llm_inner_config; self.llm_inner_alias = ""; self.llm_mode = "default"
        self.tool_config = tool_config or {}
        self._tool_defs = tool_defs or _DEFAULT_TOOL_DEFS
        self.memory = memory_store or MemoryStore()
        self.messages = []
        self.session_id = None
        self.compact_ratio = compact_ratio
        self._compact_count = 0
        self._last_summary = ""
        self._plan_mtime = 0.0
        self._plan_cache = ""
        self._gpa_md_mtime = 0.0
        self._gpa_md_cache = ""
        self._undo_stack: List[tuple] = []
        # 运行中输入队列（steer）：用户在主线程随时入队，AgentLoop 每 react 轮
        # 通过 poll_steer 回调 drain 一次；回合结束时残留自动成为下回合第一条消息。
        self._steer_queue: List[dict] = []
        self._steer_lock = threading.Lock()
        self._mode = "build"
        self._loop_mode = ""
        self.approval_config = approval_config or {}
        # 串行执行工具集合（rivulet[vision] 注册动作类工具后由 register_vision_tools 更新；
        # 批量 tool_calls 含串行工具时 AgentLoop 退化为顺序执行，避免桌面动作乱序/竞态）
        self.serial_tool_names = set()
        self.tools = ToolRegistry(on_tool_call=self._on_tool_call_name)
        self.effect_gate = None
        # C01：工厂注入的共享 bundle 租约（由 shutdown 释放，不直接 close Journal）
        self._effect_lease = None
        # C02：CLI 任务作用域取消令牌，贯穿门禁准入/审批/执行
        self._cancel_token = None
        self._owns_egress_guard = False
        if effects is not None:
            from rivulet.effects.cancel import CancelToken
            from rivulet.effects.cli_gate import CLIEffectGate
            self._cancel_token = CancelToken()
            self.effect_gate = CLIEffectGate(effects, approval=approval,
                                             task_id=f"cli-{self.id}")
        if egress_guard is None and effects is not None:
            from rivulet.effects.egress_guard import EgressGuard
            egress_guard = EgressGuard(
                effects=effects, approval=approval,
                permissions=getattr(effects, "permissions", None),
                journal=getattr(effects, "journal", None))
            self._owns_egress_guard = True
        self.egress_guard = egress_guard
        self._register_atomic_tools()
        # token 用量累计（LLM usage 字段，会话级；状态栏显示 ↑输入 ↓输出）
        self.token_in = 0
        self.token_out = 0
        # /break 打断事件（AgentLoop 共享；置位后当前对话收尾，不退出）
        self.interrupt_event = threading.Event()
        if extra_tools:
            for n, t in extra_tools.items():
                self.tools.register(n, t.get("description",""), t.get("parameters",{}), t["handler"])
        self.system_prompt = system_prompt or DEFAULT_SYSTEM_PROMPT
        self._init_llm()
        # 注册审批事件监听（shutdown() 负责退订：agent 重建/销毁前必须调用，
        # 否则 event_bus 上累积过期 handler，新旧 agent 同时弹审批窗）
        self._approval_subscribed = False
        if any(self.approval_config.get(t, False) for t in ("write","edit","cmd")):
            event_bus.subscribe(BeforeToolCallEvent, self._approval_handler)
            self._approval_subscribed = True
        # 确保 rivulet 目录结构存在
        ensure_workspace_dirs()

    def _approval_handler(self, event):
        """事件总线审批处理器"""
        if event.tool_name not in self.approval_config:
            return
        if not self.approval_config.get(event.tool_name, False):
            return
        # 工具名缩写映射
        action_map = {"write": "写入文件", "edit": "修改文件", "cmd": "执行命令"}
        action = action_map.get(event.tool_name, event.tool_name)
        desc = event.args.get("path", event.args.get("command", ""))[:200]
        reply = ask_user_handler({"question": f"审批: {action}\n{desc}", "options": [{"label":"允许","description":"执行此操作"},{"label":"拒绝","description":"取消此操作"}]})
        try:
            ans = json.loads(reply).get("answer", "")
            if ans != "允许":
                event.cancelled = True
                event.cancel_reason = "用户拒绝"
        except:
            pass

    def _accum_usage(self, usage: dict):
        """累加 LLM 返回的 token 用量（OpenAI 兼容 usage 字段，容错）。"""
        try:
            self.token_in += int(usage.get("prompt_tokens") or 0)
            self.token_out += int(usage.get("completion_tokens") or 0)
        except Exception:
            pass

    def request_interrupt(self):
        """请求打断当前对话（不退出；下一条输入会清除打断状态）。"""
        self.interrupt_event.set()

    def steer(self, text: str) -> bool:
        """运行中输入通道：把新请求/纠偏指令入队，将在当前 react 轮
        （模型回复 + 工具执行）结束后、下一轮模型调用前注入对话；
        回合恰好结束时则残留为下回合第一条消息（Agent.run 开头消费）。
        线程安全（TUI 线程随时调用）。

        注：含 `rivulet img:` 图片标记的文本在轮间注入后由 expand_image_markers
        统一展开（与 run() 的普通输入同一路径），视觉模型可读图。
        """
        if not text or not text.strip():
            return False
        with self._steer_lock:
            self._steer_queue.append({"role": "user", "content": text.strip()})
        return True

    def _drain_steer(self) -> List[dict]:
        """drain 队列全部消息（AgentLoop.poll_steer 回调；幂等：
        返回过的消息不再返回；线程安全）。"""
        with self._steer_lock:
            out = list(self._steer_queue)
            self._steer_queue.clear()
        return out

    def shutdown(self):
        """释放 agent 的全局副作用（重建/销毁实例前调用）。

        当前唯一注册：审批事件监听（BeforeToolCallEvent，__init__ 按
        approval_config 订阅）。退订后旧 agent 不再响应工具审批；
        工具注册表/串行集合等实例内状态随对象销毁自然回收。
        """
        if getattr(self, "_owns_egress_guard", False) and self.egress_guard is not None:
            try:
                self.egress_guard.close()
            except Exception:
                pass
            self._owns_egress_guard = False
        if self._approval_subscribed:
            try:
                event_bus.unsubscribe(BeforeToolCallEvent, self._approval_handler)
            except Exception:
                pass
            self._approval_subscribed = False
        # C02：取消令牌置位，停止新的工具门禁准入
        tok = getattr(self, "_cancel_token", None)
        if tok is not None:
            try:
                tok.cancel()
            except Exception:
                pass
        # C01：优先释放共享 bundle 租约（最后一个所有者才关闭 Journal）；
        # 未持有租约时仅关闭本实例自建的非共享 Journal。
        lease = getattr(self, "_effect_lease", None)
        if lease is not None:
            try:
                lease.release()
            except Exception:
                pass
            self._effect_lease = None
        gate = getattr(self, "effect_gate", None)
        if gate is not None:
            eff = getattr(gate, "effects", None)
            journal = getattr(eff, "journal", None)
            if journal is not None and not getattr(journal, "managed", False):
                try:
                    journal.close()
                except Exception:
                    pass
            approval = getattr(gate, "approval", None)
            if approval is not None and hasattr(approval, "close"):
                try:
                    approval.close()
                except Exception:
                    pass

    def _make_llm_client(self, cfg):
        guard = getattr(self, "egress_guard", None)
        try:
            return LLMClient(cfg, egress_guard=guard)
        except TypeError as e:
            if "egress_guard" in str(e):
                # 测试桩（如 StubLLMClient）不接受 egress_guard 参数；
                # 真实 LLMClient 无 guard 时仍会在 _post 拒绝发送，不会绕过门禁。
                return LLMClient(cfg)
            raise

    def _init_llm(self):
        if self.llm_mode == "inner" and self.llm_inner_config:
            alias = self.llm_inner_alias or self.llm_inner_config.get("default_model", "")
            models = self.llm_inner_config.get("models", {})
            mc = models.get(alias, {})
            cfg = LLMConfig(
                base_url=mc.get("api_base", ""),
                api_key=mc.get("api-key", mc.get("api_key")),
                model=mc.get("model_name", ""),
                temperature=mc.get("temperature", 0.5),
                timeout=mc.get("timeout", 300),
                max_retries=3,
                retry_delay=2.0,
                inner_mode=True,
                verify_ssl=mc.get("verify_ssl", False),
                token_auth=mc.get("token", False),
                extra_headers=mc.get("headers", {}),
            )
            self.llm = self._make_llm_client(cfg)
            self.llm_inner_alias = alias
        else:
            self.llm_mode = "default"
            self.llm = self._make_llm_client(self.llm_config)
        self.loop = AgentLoop(llm=self.llm, system_prompt=self.system_prompt.replace("{{WORKSPACE}}", str(WORKSPACE_ROOT)), tool_defs=self.tools.get_definitions(), tool_dispatch=self.tools.dispatch, max_turns=self._max_turns, on_token=self.on_token, on_envelope=self.on_envelope, on_usage=self._accum_usage, interrupt_event=self.interrupt_event, serial_tool_names=self.serial_tool_names, poll_steer=self._drain_steer)
        self.loop.egress_task_id = f"cli-{self.id}"
        self.loop.egress_cancel_token = self._cancel_token

    def set_llm_mode(self, mode, model_alias=None):
        """切换 LLM 网络区与激活模型代号（alias）。

        alias 提供时必须存在于目标区 models；未提供时按 llm.model（default
        区）→ 该区 default_model → 该区 models 首个键解析并落位，保证
        current_model_label 与 LLMClient 实际配置一致。切换后重建
        AgentLoop（新 LLMClient），因此运行中调用会破坏当前 react 循环——
        cli 侧一律在非运行状态触发（/config set llm.mode|llm.model）。"""
        if mode == "outer":  # 旧值兼容
            mode = "default"
        if mode == "inner":
            if not self.llm_inner_config: raise ValueError("未配置 llm-inner 内网模型")
            self.llm_mode = "inner"
            if model_alias:
                models = self.llm_inner_config.get("models", {})
                if model_alias not in models:
                    raise ValueError(f"未知模型代号 '{model_alias}', 可用: {list(models.keys())}")
                self.llm_inner_alias = model_alias
            else:
                # 无 alias：落为该区默认（llm-inner.default_model），无则首个模型
                models = self.llm_inner_config.get("models", {}) or {}
                self.llm_inner_alias = (self.llm_inner_config.get("default_model", "")
                                        if self.llm_inner_config.get("default_model", "") in models
                                        else next(iter(models), ""))
        else:
            self.llm_mode = "default"
            if model_alias:
                models = self.llm_outer_config.get("models", {})
                if model_alias not in models:
                    raise ValueError(f"未知外网模型代号 '{model_alias}', 可用: {list(models.keys())}")
                self.llm_outer_alias = model_alias
            else:
                # 无 alias：llm.model（v2.2）→ default_model（旧 config 兼容）→ 首个模型
                self.llm_outer_alias = ""
                default_alias = (self.llm_outer_config.get("model")
                                 or self.llm_outer_config.get("default_model", ""))
                models = self.llm_outer_config.get("models", {})
                if not default_alias or default_alias not in models:
                    default_alias = next(iter(models), "")
                self.llm_outer_alias = default_alias
            mc = models.get(self.llm_outer_alias or "", {}) if mode == "default" else {}
            if mode == "default" and mc:
                self.llm_config.base_url = mc.get("base_url", self.llm_config.base_url)
                self.llm_config.api_key = mc.get("api_key", self.llm_config.api_key)
                self.llm_config.model = mc.get("model", self.llm_config.model)
                self.llm_config.temperature = mc.get("temperature", self.llm_config.temperature)
                self.llm_config.max_tokens = mc.get("max_tokens", self.llm_config.max_tokens)
                self.llm_config.timeout = mc.get("timeout", self.llm_config.timeout)
        self._init_llm()

    def list_inner_models(self) -> List[Dict[str, Any]]:
        if not self.llm_inner_config: return []
        return [{"alias": alias, "model_name": cfg.get("model_name", ""), "api_base": cfg.get("api_base", ""), "token": cfg.get("token", False)} for alias, cfg in self.llm_inner_config.get("models", {}).items()]

    @property
    def current_mode(self) -> str: return self.llm_mode

    @property
    def current_model_label(self) -> str:
        if self.llm_mode == "inner": return f"inner/{self.llm_inner_alias}"
        alias = self.llm_outer_alias or self.llm_outer_config.get("model") \
            or self.llm_outer_config.get("default_model", "")
        return f"default/{alias or self.llm_config.model}"

    def list_outer_models(self) -> List[Dict[str, Any]]:
        return [{"alias": alias, "model_name": cfg.get("model", ""), "base_url": cfg.get("base_url", "")}
                for alias, cfg in self.llm_outer_config.get("models", {}).items()]

    def _gate(self, action, target, fn, *, payload=None, resource_keys=(),
              approval_required=True):
        """CLI 工具统一门禁（A01/R15）：注入 EffectRuntime 时经其执行，否则兼容旧行为。"""
        gate = getattr(self, "effect_gate", None)
        if gate is None:
            return fn()
        try:
            return gate.run(action, target, fn, payload=payload,
                            resource_keys=resource_keys,
                            approval_required=approval_required,
                            cancel_token=getattr(self, "_cancel_token", None))
        except Exception as e:
            from rivulet.effects.executor import EffectDenied
            if isinstance(e, EffectDenied):
                return json.dumps({"error": f"门禁拒绝: {e}"}, ensure_ascii=False)
            raise

    def _on_tool_call_name(self, name, args, result):
        args_preview = json.dumps(args, ensure_ascii=False)[:200]
        result_preview = str(result)[:100].replace("\n", "\\n")
        LC = "\033[96m"  # light cyan
        R = "\033[0m"
        print(f"{LC}[工具调用]{R} {name}({args_preview})")
        print(f"{LC}[工具结果]{R} {name} -> {len(result)} chars: {result_preview}")

    def _register_atomic_tools(self):
        td = self._tool_defs
    
        def _read(args):
            path = args.get("path", "")
            try:
                text = Path(path).read_text(encoding="utf-8")
                tc = self.tool_config.get("read", {})
                ml = tc.get("max_lines", 0)
                mt = tc.get("max_tokens", 50000)
                if ml > 0:
                    lines = text.splitlines()
                    if len(lines) > ml:
                        text = "\n".join(lines[:ml]) + f"\n...<truncated {len(lines)-ml} lines>"
                if mt > 0:
                    tokens = _estimate_tokens(text)
                    if tokens > mt:
                        ratio = mt / tokens
                        trunc_len = int(len(text) * ratio)
                        text = text[:trunc_len] + f"\n...<truncated ~{tokens-mt} tokens>"
                return text
            except Exception as e: return json.dumps({"error": str(e)}, ensure_ascii=False)
    
        def _write(args):
            path = args.get("path", ""); content = args.get("content", "")
            try:
                p = Path(path)
                if self._mode == "plan" and not str(p.resolve()).startswith(str((WORKSPACE_ROOT / "plan").resolve())):
                    return json.dumps({"error": "Plan模式下只允许写入 {{WORKSPACE}}/plan/ 目录"}, ensure_ascii=False)
                if p.exists():
                    self._undo_stack.append((path, p.read_text(encoding="utf-8")))
                    if len(self._undo_stack) > 20: self._undo_stack.pop(0)
                tc = self.tool_config.get("write", {})
                mt = tc.get("max_tokens", 1048576)
                if mt > 0:
                    tokens = _estimate_tokens(content)
                    if tokens > mt:
                        return json.dumps({"error": f"Content too large ({tokens} tokens > {mt})"}, ensure_ascii=False)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
                return json.dumps({"ok": True, "path": path, "bytes": len(content)}, ensure_ascii=False)
            except Exception as e: return json.dumps({"error": str(e)}, ensure_ascii=False)
    
        def _grep(args):
            pattern = args.get("pattern", ""); path = args.get("path", ".")
            try:
                tc = self.tool_config.get("grep", {})
                mr = tc.get("max_results", 100)
                results = []
                p = Path(path)
                files = [p] if p.is_file() else p.rglob("*")
                for fp in files:
                    if fp.is_file():
                        try:
                            text = fp.read_text(encoding="utf-8", errors="ignore")
                            for i, line in enumerate(text.splitlines(), 1):
                                if re.search(pattern, line): results.append(f"{fp}:{i}: {line.strip()[:200]}")
                        except: pass
                return "\n".join(results[:mr]) or "无匹配"
            except Exception as e: return json.dumps({"error": str(e)}, ensure_ascii=False)

        def _edit(args):
            path = args.get("path", "")
            if not path:
                return json.dumps({"error": "path 不能为空"}, ensure_ascii=False)
            try:
                p = Path(path)
                if self._mode == "plan" and not str(p.resolve()).startswith(str((WORKSPACE_ROOT / "plan").resolve())):
                    return json.dumps({"error": "Plan模式下只允许修改 {{WORKSPACE}}/plan/ 目录"}, ensure_ascii=False)
                if not p.exists():
                    return json.dumps({"error": f"文件不存在: {path}"}, ensure_ascii=False)
                text = p.read_text(encoding="utf-8")
                tc = self.tool_config.get("edit", {})
                mt = tc.get("max_tokens", 50000)
                if mt > 0 and _estimate_tokens(text) > mt:
                    return json.dumps({"error": f"文件过大 (>{mt} tokens)"}, ensure_ascii=False)
                self._undo_stack.append((path, text))
                if len(self._undo_stack) > 20: self._undo_stack.pop(0)
                old = args.get("old")
                if old is not None:
                    # 文本替换模式
                    new = args.get("new", "")
                    replace_all = args.get("replace_all", False)
                    new_text = text.replace(old, new) if replace_all else text.replace(old, new, 1)
                    if new_text == text:
                        return json.dumps({"error": "未找到匹配的文本"}, ensure_ascii=False)
                else:
                    # 行号模式
                    line_start = args.get("line_start")
                    line_end = args.get("line_end")
                    if line_start is None:
                        return json.dumps({"error": "请提供 old+new 或 line_start+line_end"}, ensure_ascii=False)
                    lines = text.splitlines(keepends=True)
                    if line_start < 1 or line_start > len(lines):
                        return json.dumps({"error": f"行号越界: {line_start}, 总行数: {len(lines)}"}, ensure_ascii=False)
                    if line_end is None:
                        line_end = line_start
                    if line_end > len(lines):
                        line_end = len(lines)
                    new_text = args.get("new", "")
                    new_text = "".join(lines[:line_start-1]) + new_text + "".join(lines[line_end:])
                if not new_text.strip():
                    return json.dumps({"error": "编辑结果不能为空（不可删除整个文件）"}, ensure_ascii=False)
                p.write_text(new_text, encoding="utf-8")
                return json.dumps({"ok": True, "path": path, "bytes": len(new_text)}, ensure_ascii=False)
            except Exception as e:
                return json.dumps({"error": str(e)}, ensure_ascii=False)
    
        def _cmd(args):
            mode = args.get("mode", "shell")
            # spawn 模式：创建子智能体
            if mode == "spawn":
                return self._spawn_handler(args)
            # ask 模式：向用户提问
            if mode == "ask":
                return ask_user_handler(args)
            # shell 模式（默认）：执行命令
            command = args.get("command", "")
            if not command:
                return json.dumps({"error": "shell模式需要 command 参数"}, ensure_ascii=False)
            # 最佳尝试：检测危险删除命令并备份目标文件
            _dangerous = ["rm ", "rm -", "del ", "del.", "remove-item", "Remove-Item", "rmdir ", "rmtree", "unlink", "删除", "DEL /F"]
            if any(kw in command for kw in _dangerous):
                for _m in re.finditer(r'(?:rm|del|remove-item|Remove-Item|rmdir|rmtree|unlink)\s+["\']?([^\s"\'&|;]+)', command):
                    _fp = _m.group(1)
                    _p = Path(_fp)
                    if _p.exists() and _p.is_file():
                        self._undo_stack.append((str(_p), _p.read_text(encoding="utf-8")))
                        if len(self._undo_stack) > 20:
                            self._undo_stack.pop(0)
                        print(f"[undo] 已备份删除目标: {_fp}")
            tc = self.tool_config.get("cmd", {})
            # 默认超时 120s（可用 config tools.cmd.timeout 调整）：子进程挂起时若无超时，
            # subprocess.run 永不返回会锁死 AgentLoop（/break 也打断不了 subprocess）
            timeout = args.get("timeout", 0) or tc.get("timeout", 120)
            background = args.get("background", False)
            mt = tc.get("max_tokens", 50000)

            # 后台模式：启动后立即返回，不等待
            if background:
                subprocess.Popen(command, shell=True)
                return json.dumps({"status": "started", "command": command[:200]}, ensure_ascii=False)

            try:
                r = subprocess.run(command, shell=True, capture_output=True, text=True,
                                  timeout=timeout if timeout > 0 else None)
                out = r.stdout
                if r.stderr: out += f"\nSTDERR:\n{r.stderr}"
                return out[:mt] or "(无输出)"
            except subprocess.TimeoutExpired:
                return json.dumps({"error": f"Timeout ({timeout}s), 进程仍在运行"}, ensure_ascii=False)
            except Exception as e:
                return json.dumps({"error": str(e)}, ensure_ascii=False)
    
        self.tools.register("read", td["read"]["description"], td["read"]["parameters"],
                            lambda a: self._gate("read", a.get("path", ""),
                                                 lambda: _read(a), approval_required=False))
        self.tools.register("write", td["write"]["description"], td["write"]["parameters"],
                            lambda a: self._gate("write", a.get("path", ""),
                                                 lambda: _write(a),
                                                 payload={"content": a.get("content", "")},
                                                 resource_keys=[f"file:{a.get('path', '')}"]))
        self.tools.register("grep", td["grep"]["description"], td["grep"]["parameters"], _grep)
        self.tools.register("edit", td["edit"]["description"], td["edit"]["parameters"],
                            lambda a: self._gate("write", a.get("path", ""),
                                                 lambda: _edit(a),
                                                 resource_keys=[f"file:{a.get('path', '')}"]))
        self.tools.register("cmd", td["cmd"]["description"], td["cmd"]["parameters"],
                            lambda a: (self._gate("shell", a.get("command", ""),
                                                  lambda: _cmd(a),
                                                  resource_keys=["shell"])
                                       if a.get("mode", "shell") == "shell" else _cmd(a)))

    
    def _spawn_handler(self, args):
        task = args.get("task","")
        if not task: return json.dumps({"error":"task required"}, ensure_ascii=False)
        ctx = args.get("context",""); fmt = args.get("output_format","")
        schema_str = args.get("schema", "")  # JSON schema 契约
        model_override = args.get("model", "")  # 模型路由
        # 创建 SpawnHandle 和进度文件
        import time as _st
        ts = _st.strftime("%Y%m%d_%H%M%S")
        child_id = f"{self.id}_{ts}"
        progress_file = WORKSPACE_ROOT / "tmp" / f"{child_id}_progress.md"
        progress_file.parent.mkdir(parents=True, exist_ok=True)
        progress_file.write_text(f"# 子任务进度 - {child_id}\n\n任务: {task}\n\n状态: 运行中\n", encoding="utf-8")
        max_retries = 3
        attempt = 0
        self.loop._set_phase(Phase.WAITING_CHILD, f"spawn {child_id}")
        try:
            while attempt < max_retries:
                attempt += 1
                prompt = f"你是专注执行子任务的智能体。\n\n任务: {task}\n"
                if ctx: prompt += f"\n背景:\n{ctx}\n"
                if fmt: prompt += f"\n请以如下格式返回:\n{fmt}\n"
                if schema_str:
                    prompt += f"\n你必须返回如下 JSON 格式（严格符合 schema）：\n{schema_str}\n"
                child = Agent(llm_config=self.llm_config, system_prompt=prompt, memory_store=self.memory, max_turns=self._max_turns, name=f"child-{self.name}", parent=self, llm_inner_config=self.llm_inner_config, effects=(self.effect_gate.effects if self.effect_gate is not None else None), approval=getattr(self.effect_gate, "approval", None), egress_guard=self.egress_guard)
                child.llm_mode = self.llm_mode
                if model_override:
                    child.llm_inner_alias = model_override
                child._init_llm()
                # 子 Agent 定期写入进度
                _progress_file = progress_file
                _orig_on_token = child.on_token
                def _progress_writer(t, pf=_progress_file):
                    try:
                        if pf.stat().st_size < 50000:
                            with open(pf, "a", encoding="utf-8") as f:
                                f.write(t)
                    except: pass
                    if _orig_on_token: _orig_on_token(t)
                child.on_token = _progress_writer
                child.loop.on_token = _progress_writer
                result = child.run(task, stream=False)
                if result.failed:
                    progress_file.write_text(f"# 子任务进度 - {child_id}\n\n状态: 失败\n错误: {result.error}\n", encoding="utf-8")
                    if attempt < max_retries: continue
                    return json.dumps({"error": result.error, "progress_file": str(progress_file)}, ensure_ascii=False)
                content = result.content
                progress_file.write_text(f"# 子任务进度 - {child_id}\n\n状态: 完成\n", encoding="utf-8")
                # Schema 验证（带重试反馈）
                if schema_str:
                    try:
                        expected = json.loads(schema_str.replace("'", "\""))
                        parsed = json.loads(content)
                        if isinstance(expected, dict) and expected:
                            missing = [k for k in expected if k not in parsed]
                            if missing:
                                if attempt < max_retries:
                                    # 告知具体缺失字段后重试
                                    ctx_extra = f"\n前一次输出缺少以下字段: {missing}\n请务必包含这些字段。"
                                    if ctx: ctx += ctx_extra
                                    else: ctx = ctx_extra
                                    continue
                                return json.dumps({"error": f"Schema 验证失败，缺少字段: {missing}", "result": content, "progress_file": str(progress_file)}, ensure_ascii=False)
                        content = json.dumps(parsed, ensure_ascii=False)
                    except (json.JSONDecodeError, Exception):
                        if attempt < max_retries:
                            ctx_extra = f"\n前一次输出不是有效 JSON，请严格按 schema 格式返回。"
                            if ctx: ctx += ctx_extra
                            else: ctx = ctx_extra
                            continue
                        return json.dumps({"error": "Schema 验证失败：输出不是有效 JSON", "result": content, "progress_file": str(progress_file)}, ensure_ascii=False)
                return json.dumps({"result": content, "child_id": child_id, "progress_file": str(progress_file)}, ensure_ascii=False)
            return json.dumps({"error": "Spwan 失败，已达最大重试次数", "progress_file": str(progress_file)}, ensure_ascii=False)
        finally:
            self.loop._set_phase(Phase.IDLE, f"spawn_done {child_id}")

    def _format_system_prompt(self):
        """返回完整 system prompt（{{WORKSPACE}} 占位符替换为实际工作区路径）"""
        base_prompt = self.system_prompt.replace("{{WORKSPACE}}", str(WORKSPACE_ROOT))
        from rivulet.skill_loader import skill_context
        local_context = skill_context(getattr(self, "_skill_task", ""))
        selected = getattr(self, "_local_skill_text", "")
        if local_context:
            base_prompt += "\n\n" + local_context
        if selected:
            base_prompt += "\n\n" + selected
        if not self.session_id:
            return base_prompt
        plan_path = WORKSPACE_ROOT / "plan" / f"{self.session_id}.md"
        history_path = WORKSPACE_ROOT / "history" / f"{self.session_id}.md"
        wm_path = WORKSPACE_ROOT / "working_memory" / f"{self.session_id}.md"
        parts = [base_prompt]
        # Explicitly managed records are reference data for this turn only.
        from rivulet.knowledge import context_for
        latest_user = next((m.get("content", "") for m in reversed(self.messages)
                            if m.get("role") == "user" and isinstance(m.get("content"), str)), "")
        from rivulet.project_context import project_instructions
        project_context = project_instructions()
        if project_context:
            parts.append("\n" + project_context)
        knowledge_context = context_for(latest_user[:4000], WORKSPACE_ROOT)
        if knowledge_context:
            parts.append("\n## 本地参考记录\n" + knowledge_context)
        # 告知 agent 关键路径与 home 共享说明（v2.3 软链直通语义）
        hp = _load_home_path()
        home_hint = ""
        if hp:
            try:
                if _is_home_dir(hp):
                    home_hint = "\n共享说明: 本机即家目录，工作区数据仅在本目录，不与其他工作区互通。"
                else:
                    zone = Path(hp).expanduser() / _SYNC_ZONE / _local_dir_name() / "rivulet"
                    home_hint = (f"\n共享说明: 本工作区数据目录（rivulet/plan、rivulet/input、rivulet/output 等）"
                                 f"已实时直通 home 私有分区 {zone} —— home 对应位置与本工作区是同一份"
                                 f"文件，直接按本地路径读写即可，无需修改路径名。")
            except Exception:
                pass
        parts.append(f"\n## 当前会话\n工作目录: {Path.cwd()}\n用户上传: {WORKSPACE_ROOT / 'input'}\n结果输出: {WORKSPACE_ROOT / 'output'}\n规划文件: {plan_path}\n历史文件: {history_path}\n工作记忆: {wm_path}{home_hint}")
        # 注入 Working Memory 内容（有实际内容时）
        if wm_path.exists():
            wm_content = wm_path.read_text(encoding="utf-8").strip()
            if wm_content and len(wm_content) > 50:
                wm_inject = wm_content[:2000]
                if len(wm_content) > 2000:
                    wm_inject += "\n\n...<truncated>"
                parts.append(f"\n### 工作记忆内容\n{wm_inject}")
        if plan_path.exists():
            mtime = plan_path.stat().st_mtime
            if mtime != self._plan_mtime:
                self._plan_mtime = mtime
                self._plan_cache = plan_path.read_text(encoding="utf-8").strip()
            if self._plan_cache:
                parts.append(f"\n### 当前规划内容\n{self._plan_cache}")
        ws_md = None
        for _name in (".rivulet.md", ".gpa.md"):  # 兼容原型 gpa 的 .gpa.md 约定
            _cand = Path(_name)
            if _cand.exists():
                ws_md = _cand
                break
        if ws_md is not None:
            mtime = ws_md.stat().st_mtime
            if mtime != self._gpa_md_mtime:
                self._gpa_md_mtime = mtime
                self._gpa_md_cache = ws_md.read_text(encoding="utf-8").strip()
            if self._gpa_md_cache:
                parts.append(f"\n## 项目约定\n{self._gpa_md_cache}")
        # 注入技能 & 知识清单（动态扫描 rivulet/skill 与 rivulet/knowledge，新增文件自动可见）
        sk = _skill_knowledge_inject()
        if sk:
            parts.append("\n## 技能 & 知识清单\n" + sk)
        # 注入活跃目标
        active_goals = self._load_active_goals()
        if active_goals:
            goal_lines = []
            for g in active_goals:
                goal_lines.append(f"- [{g['priority']}] {g['title']} — {g['file']}")
            parts.append("\n## 活跃目标\n" + "\n".join(goal_lines))
        # 注入循环模式指令
        loop_labels = {"turn": "Turn Loop — 执行当前 Goal 的下一步",
                       "goal": "Goal Loop — 自动推进所有活跃目标",
                       "active": "Active Loop — 主动探索可推进目标"}
        if self._loop_mode in loop_labels:
            parts.append(f"\n## 当前循环模式：{loop_labels[self._loop_mode]}")
        return "\n".join(parts)

    def run(self, user_input, stream=True):
        self._skill_task = user_input
        # 清除 /break 打断状态（打断后可继续输入开启新对话）
        self.interrupt_event.clear()
        # 回合间残留的 steer 消息（上回合结束前用户刚输入、循环未及消费）先注入：
        # 语义 = 本回合的前导 user 消息（连续 user 消息在 OpenAI 兼容 API 上合法）
        for m in self._drain_steer():
            self.messages.append(m)
        self.messages.append({"role":"user","content":user_input})
        # 每轮对话前与家目录同步（幂等）：其他目录新产生的文件自动同步到家目录
        try:
            sync_home_dirs()
        except Exception:
            pass
        # 检测模式切换（命令风格：/plan, /build）
        ul = user_input.strip().lower()
        if ul == "/plan" or ul.startswith("/plan "):
            self._mode = "plan"
            print(f"\n[模式] Plan 模式 — 仅允许写入 {{WORKSPACE}}/plan/")
            return LoopResult(content="已切换至 Plan 模式")
        elif ul == "/build" or ul.startswith("/build "):
            self._mode = "build"
            print(f"\n[模式] Build 模式 — 正常操作")
            return LoopResult(content="已切换至 Build 模式")
        # 检测特殊命令（命令风格：/undo, /audit, /goal）
        if ul == "/undo" or ul.startswith("/undo "):
            return LoopResult(content=self._undo_last())
        if ul == "/audit" or ul.startswith("/audit "):
            ctx = ul[6:].strip()
            return LoopResult(content=self._do_audit(ctx))
        if ul == "/goal" or ul.startswith("/goal "):
            goal_title = ul[5:].strip()
            if goal_title:
                return LoopResult(content=self._create_goal(goal_title))
            return LoopResult(content=json.dumps({"ok": False, "error": "请提供 Goal 标题，格式：/goal <标题>"}, ensure_ascii=False))
        # 检测循环模式（命令风格 + 自然语言触发）
        if ul == "/loop" or ul.startswith("/loop "):
            rest = ul[5:].strip()
            mode_map = {"turn": "turn", "goal": "goal", "active": "active",
                        "off": "", "stop": "", "exit": ""}
            if rest in mode_map:
                self._loop_mode = mode_map[rest]
                labels = {"turn": "Turn Loop — 执行当前 Goal 的下一步",
                          "goal": "Goal Loop — 自动推进所有活跃目标",
                          "active": "Active Loop — 主动探索可推进目标"}
                if self._loop_mode:
                    print(f"\n[循环] {labels[self._loop_mode]}")
                    return LoopResult(content=labels[self._loop_mode])
                else:
                    print("\n[循环] 已退出循环模式")
                    return LoopResult(content="已退出循环模式")
            return LoopResult(content=f"未知模式: {rest}，可选: turn/goal/active/off")
        elif any(w in user_input for w in ["继续推进", "自动执行", "主动找活干"]):
            if "继续推进" in user_input:
                self._loop_mode = "turn"
                print("\n[循环] Turn Loop — 执行当前 Goal 的下一步")
            elif "自动执行" in user_input:
                self._loop_mode = "goal"
                print("\n[循环] Goal Loop — 自动推进所有活跃目标")
            elif "主动找活干" in user_input:
                self._loop_mode = "active"
                print("\n[循环] Active Loop — 主动探索可推进目标")
        # 退出循环（独立检测，不依赖输入前缀）
        if self._loop_mode and any(w in user_input for w in ["停下", "退出循环", "暂停"]):
            self._loop_mode = ""
            print("\n[循环] 已退出循环模式")
        # 首次有效输入（非 / 命令）时创建 session
        if self.session_id is None and not user_input.startswith("/"):
            import time as _ts
            self.session_id = _ts.strftime("%Y-%m-%d-%H-%M-%S")
            plan_path = WORKSPACE_ROOT / "plan" / f"{self.session_id}.md"
            history_path = WORKSPACE_ROOT / "history" / f"{self.session_id}.md"
            wm_path = WORKSPACE_ROOT / "working_memory" / f"{self.session_id}.md"
            plan_path.parent.mkdir(parents=True, exist_ok=True)
            history_path.parent.mkdir(parents=True, exist_ok=True)
            wm_path.parent.mkdir(parents=True, exist_ok=True)
            plan_path.write_text(f"# 规划 - {self.session_id}\n\n", encoding="utf-8")
            history_path.write_text(f"# 历史 - {self.session_id}\n\n", encoding="utf-8")
            # 初始化 WM 文件——结构化模板，引导 Agent 按格式填写
            memory_recall = ""
            try:
                recalled = self.memory.recall()
                if recalled.strip() and recalled != "[]":
                    memory_recall = recalled[:2000]
            except:
                pass
            wm_template = (
                f"# 工作记忆 - {self.session_id}\n\n"
                "## 当前任务\n（待Agent填写）\n\n"
                "## 相关历史记忆\n"
                f"{memory_recall or '（无相关记忆）'}\n\n"
                "## 分析发现\n（待Agent填写）\n\n"
                "## 技术决策\n（待Agent填写）\n\n"
                "## 执行状态\n"
                "- 当前步骤：\n"
                "- 已完成：\n"
                "- 待处理：\n\n"
                "## 关键洞察\n（待Agent填写）\n"
            )
            wm_path.write_text(wm_template.strip(), encoding="utf-8")
        # 将用户消息写入历史文件（在 loop.run 之前，确保排在 assistant 前面）
        if self.session_id and not user_input.startswith("/"):
            self._write_to_history("user", user_input)
        # 更新 loop 的 system prompt 以包含路径信息
        if self.session_id:
            self.loop.system_prompt = self._format_system_prompt()
        if self._should_compact():
            print("\n[上下文压缩] 触发自动压缩...")
            self.compact()
        result = self.loop.run(self.messages, stream=stream)
        # 对话结束后再同步一次：本轮新产生的文件（plan/history/memory 等）及时推送
        try:
            sync_home_dirs()
        except Exception:
            pass
        if result.messages:
            self.messages = [m for m in result.messages if m.get("role") != "system"]
        return result

    @property
    def _context_len(self) -> int:
        """获取模型上下文长度"""
        if self.llm_mode == "inner" and hasattr(self.llm, 'config'):
            return getattr(self.llm.config, 'context_length', 32000)
        return 128000

    def _estimate_usage(self) -> float:
        """估计上下文使用比例 0.0-1.0"""
        if not self.messages: return 0.0
        text = json.dumps(self.messages, ensure_ascii=False)
        # errors=replace：消息含非法 surrogate 时容错（不中断会话），同 core_lite.SessionContext
        estimated = len(text.encode('utf-8', errors='replace')) // 3  # 约 3 字节/token
        return estimated / self._context_len

    def _should_compact(self) -> bool:
        return self._estimate_usage() >= self.compact_ratio
    
    def _write_to_history(self, role: str, content: str):
        """将一条消息写入当前会话的历史文件。
        
        role: user / assistant / toolcall
        """
        if not self.session_id:
            return
        import time as _ts
        path = WORKSPACE_ROOT / "history" / f"{self.session_id}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        ts = _ts.strftime("%Y-%m-%d %H:%M:%S")
        with open(path, "a", encoding="utf-8") as f:
            label = {"user": "用户", "assistant": "助手", "toolcall": "工具调用"}.get(role, role)
            f.write(f"\n## {label} @ {ts}\n\n{content}\n")

    def compact(self, keep_last_user: bool = True):
        """压缩上下文：摘要在内存中替换旧消息，保留最后一条用户消息。

        不再写入 history（由 _write_to_history 专职负责）。
        自动触发时（Agent.run 内），最后一条 user 消息就是本轮用户输入，
        压缩后必须保留，否则模型会忘记用户刚说的话。
        """
        if not self.messages or not self.session_id:
            if not self.messages:
                print("[上下文压缩] 无消息，跳过")
            return
        # 保存当前 phase，切换到压缩阶段
        saved_phase = self.loop.phase
        self.loop._set_phase(Phase.COMPACTION, "开始压缩上下文")
        try:
            ratio = self._estimate_usage()
            history_path = WORKSPACE_ROOT / "history" / f"{self.session_id}.md"
            plan_path = WORKSPACE_ROOT / "plan" / f"{self.session_id}.md"
            # ★ 提取最后一条用户消息（本轮输入刚被 Agent.run 追加，压缩后不能丢）
            last_user = ""
            if keep_last_user:
                for m in reversed(self.messages):
                    if m.get("role") == "user" and m.get("content"):
                        last_user = str(m["content"]).strip()
                        break
            # 尝试 LLM 摘要
            summary = ""
            try:
                # 完整传递对话历史（与 core_lite.SessionContext 一致）：
                # 头部截断 [:6000] 会丢最近几轮上下文，导致摘要空泛、模型对进展断片
                _hist = json.dumps(self.messages, ensure_ascii=False)
                # 清洗非法 surrogate，避免摘要请求编码失败（同 core_lite 的 _sanitize_surrogates）
                _hist = re.sub(r"[\ud800-\udfff]", "\ufffd", _hist)
                _prompt = (
                    "请对以下对话做简洁摘要，保留关键决策、结论和未完成事项。"
                    "对话内容如下（JSON 数组，每项 role/content）：\n\n"
                    f"{_hist}\n\n"
                    "请直接输出摘要正文（200 字以内），不要输出 JSON。"
                )
                # 多轮压缩接力：把上一次摘要融入本次输入，避免历史摘要丢失
                if self._last_summary:
                    _prompt = (
                        f"此前第 {self._compact_count} 次压缩摘要（请融入，勿丢失其关键信息）："
                        f"{self._last_summary}\n\n" + _prompt
                    )
                from rivulet.effects.transport import egress_context_scope
                with egress_context_scope(task_id=self.session_id or f"cli-{self.id}",
                                          run_id=f"{self.session_id or self.id}-compact-{self._compact_count + 1}",
                                          cancel_token=self._cancel_token):
                    resp = self.llm.chat([
                        {"role": "system", "content": "你是对话摘要助手。"},
                        {"role": "user", "content": _prompt}
                    ])
                self._accum_usage(resp.usage)
                if (not resp.failed and resp.content
                        and not resp.content.strip().startswith("{")):
                    summary = resp.content
            except: pass
            if not summary:
                summary = (f"（上下文压缩 #{self._compact_count + 1}，"
                           f"压缩前占用 {ratio*100:.0f}%）")
            self._last_summary = summary
            self._compact_count += 1
            before = len(self.messages)
            # 压缩后的上下文：system 摘要 + 用户刚说的话
            # （system prompt 由 run() 统一注入 loop，不再内嵌避免重复浪费 token；
            #   语义与 core_lite.SessionContext 一致：历史 → [摘要, 最后用户消息]）
            self.messages = [
                {"role": "system", "content": f"[上下文压缩 #{self._compact_count}] {summary}\n\n历史文件: {history_path}\n规划文件: {plan_path}"},
            ]
            if last_user:
                self.messages.append({"role": "user", "content": last_user})
            after_ratio = self._estimate_usage()
            kept = "是" if last_user else "否"
            print(f"\n[上下文压缩] {before}条→{len(self.messages)}条 | "
                  f"{ratio*100:.0f}%→{after_ratio*100:.0f}% | "
                  f"保留用户消息: {kept} | 历史: {history_path}\n")
        finally:
            # 恢复保存的 phase
            self.loop._set_phase(saved_phase, "压缩完成")
    
    def load_skill(self, skill_path):
        skill_def = load_skill_yaml(skill_path)
        if not hasattr(self, "_pre_workflow_prompt"):
            self._pre_workflow_prompt = self.system_prompt
        self._local_skill_text = ""
        apply_skill_to_agent(self, skill_def)
        return self

    def load_local_skill(self, name):
        from rivulet.skill_loader import load_skill
        skill, body = load_skill(name)
        if hasattr(self, "_pre_workflow_prompt"):
            self.system_prompt = self._pre_workflow_prompt
            del self._pre_workflow_prompt
            self._skill_def = None
            self._skill_dag = None
        self._local_skill_text = f"## 本地技能说明\n### {skill.name}\n{body[:12000]}"
        return self
    
    def reset(self):
        self.messages = []
        with self._steer_lock:
            self._steer_queue.clear()  # 未消费的 steer 消息不进入新会话
        self.session_id = None
        self.loop._set_phase(Phase.IDLE, "reset")
        self._undo_stack = []
        self._loop_mode = ""
        # 压缩状态一并重置，避免新会话摘要串味、编号不归零
        self._compact_count = 0
        self._last_summary = ""
        # token 计数清零（新会话）
        self.token_in = 0
        self.token_out = 0

    def _undo_last(self):
        if not self._undo_stack:
            return json.dumps({"ok": False, "error": "无可回退的修改"}, ensure_ascii=False)
        path, content = self._undo_stack.pop()
        Path(path).write_text(content, encoding="utf-8")
        return json.dumps({"ok": True, "undo": path}, ensure_ascii=False)

    def _do_audit(self, task_context=""):
        prompt = "你是代码审查智能体。审查以下工作成果，找出潜在问题、改进建议。\n"
        if self.session_id:
            plan_path = WORKSPACE_ROOT / "plan" / f"{self.session_id}.md"
            history_path = WORKSPACE_ROOT / "history" / f"{self.session_id}.md"
            prompt += f"\n## 会话参考\n- 规划文件: {plan_path}\n- 历史文件: {history_path}"
        if task_context:
            prompt += f"\n\n## 审查重点\n{task_context}"
        child = Agent(llm_config=self.llm_config, system_prompt=prompt, name=f"auditor-{self.id}", llm_inner_config=self.llm_inner_config)
        child.llm_mode = self.llm_mode
        child._init_llm()
        result = child.run("请审查当前工作成果，使用 read 工具读取相关文件后提供改进建议。", stream=False)
        if result.failed:
            return json.dumps({"error": result.error}, ensure_ascii=False)
        return json.dumps({"audit": result.content}, ensure_ascii=False)

    def _load_active_goals(self):
        """扫描 goals/ 目录，返回未完成的目标列表（按优先级排序）"""
        from pathlib import Path as _Path
        goals_dir = WORKSPACE_ROOT / "goals"
        if not goals_dir.exists():
            return []
        active = []
        for gf in goals_dir.glob("*.md"):
            try:
                content = gf.read_text(encoding="utf-8")
                m = re.search(r'^IS_DONE\s*=\s*(True|False)', content, re.MULTILINE)
                if not m or m.group(1) == "True":
                    continue
                title_m = re.search(r'^#\s+(.+)', content, re.MULTILINE)
                title = title_m.group(1) if title_m else gf.stem
                prio_m = re.search(r'^PRIORITY\s*=\s*(P[0-3])', content, re.MULTILINE)
                priority = prio_m.group(1) if prio_m else "P2"
                active.append({"title": title, "priority": priority, "file": gf.name})
            except:
                continue
        order = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
        active.sort(key=lambda g: order.get(g["priority"], 99))
        return active

    def _create_goal(self, goal_title):
        """创建 Goal 文件，写入结构化模板"""
        if not goal_title.strip():
            return json.dumps({"ok": False, "error": "Goal 标题不能为空"}, ensure_ascii=False)
        # 从标题生成文件名
        safe_name = re.sub(r'[\\/:*?"<>|]', '_', goal_title.strip())[:80]
        goal_path = WORKSPACE_ROOT / "goals" / f"{safe_name}.md"
        if goal_path.exists():
            return json.dumps({"ok": False, "error": f"Goal 已存在: {goal_path.name}"}, ensure_ascii=False)
        ensure_workspace_dirs()
        template = (
            "IS_DONE = False\n"
            f"PRIORITY = P2\n\n"
            f"# {goal_title}\n\n"
            "## 进度摘要\n（待Agent填写当前进展）\n\n"
            "## 当前计划\n"
            "- [ ] （待Agent填写具体步骤）\n\n"
            "## 历史记录\n"
            "（待Agent填写推进记录）\n"
        )
        goal_path.write_text(template, encoding="utf-8")
        return json.dumps({"ok": True, "goal": goal_path.name, "path": str(goal_path)}, ensure_ascii=False)

# ─── Skill ──────────────────────────────────────────────────────────────

try: yaml_mod = __import__("yaml")
except: yaml_mod = None

def load_skill_yaml(path):
    if yaml_mod is None: raise ImportError("pyyaml required")
    return yaml_mod.safe_load(path.read_text(encoding="utf-8"))

def apply_skill_to_agent(agent, skill_def):
    name = skill_def.get("name","unnamed")
    desc = skill_def.get("description","")
    nodes = skill_def.get("nodes",[])
    ndesc = "\n".join(f"  - [{n['id']}]: {n.get('prompt','')[:80]}" for n in nodes)
    agent.system_prompt = f"你现在执行 Skill: {name}\n{desc}\n\n工作流节点:\n{ndesc}\n\n按工作流顺序执行。信息不足用 ask_user。"
    agent.loop.system_prompt = agent.system_prompt
    agent._skill_def = skill_def
    agent._skill_dag = build_dag(skill_def)

def build_dag(skill_def):
    nodes = skill_def.get("nodes",[])
    edges = skill_def.get("edges",[])
    return {
        "name": skill_def.get("name",""),
        "nodes": [{"id":n["id"],"prompt":n.get("prompt",""),"tools":n.get("tools",[]),"output_schema":n.get("output_schema"),"input_from":n.get("input_from",[]),"model":n.get("model")} for n in nodes],
        "edges": [{"from":e["from"],"to":e["to"],"transform":e.get("transform"),"condition":e.get("condition")} for e in edges],
        "router": skill_def.get("router"),
    }


def _evaluate_condition(result: str, condition: str) -> bool:
    """评估边条件，result 是上游节点输出，condition 是条件表达式"""
    if not condition:
        return True  # 无条件 = 总是通过
    try:
        # 支持简单条件：检查结果中是否包含/不包含某文本
        if condition.startswith("contains:"):
            keyword = condition[9:]
            return keyword in result
        if condition.startswith("not_contains:"):
            keyword = condition[12:]
            return keyword not in result
        if condition == "has_error":
            return "error" in result.lower() or "ERROR" in result
        if condition == "no_error":
            return "error" not in result.lower() and "ERROR" not in result
        # 默认通过
        return True
    except:
        return True


def _parallel_run_nodes(agent, nodes, results, edges):
    """并行执行一批节点，收集结果，成功则记录，失败则存None（故障隔离）"""
    import threading as _th
    lock = _th.Lock()
    threads = []
    
    def _run_node(nid):
        node = next((n for n in nodes if n["id"] == nid), None)
        if not node:
            return
        inp_parts = []
        for src in node.get("input_from", []):
            val = results.get(src)
            if val is None:
                # 上游失败，跳过此节点（故障隔离）
                with lock:
                    results[nid] = None
                return
            if val and val != "__NULL__":
                inp_parts.append(str(val))
        # 检查条件边：所有指向本节点的边条件必须满足
        incoming = [e for e in edges if e["to"] == nid]
        for e in incoming:
            src_val = results.get(e["from"], "")
            if src_val is None:
                with lock:
                    results[nid] = None
                return
            if not _evaluate_condition(str(src_val) if src_val else "", e.get("condition", "")):
                with lock:
                    results[nid] = None  # 条件不满足 = 跳过
                return
        inp = "\n".join(inp_parts) if inp_parts else ""
        # 支持模型分层
        model = node.get("model", "")
        prompt = f"你是节点 [{nid}] 的执行者。\n{node.get('prompt','')}"
        child = Agent(llm_config=agent.llm_config, system_prompt=prompt, memory_store=agent.memory, name=f"node-{nid}", llm_inner_config=agent.llm_inner_config)
        if model:
            try:
                child.set_llm_mode("inner", model)
            except: pass
        r = child.run(f"{node.get('prompt','')}\n\n输入:\n{inp}", stream=False)
        with lock:
            if r.failed:
                results[nid] = None  # 故障隔离
            else:
                # DAG 节点 output_schema 校验
                node_output_schema = node.get("output_schema")
                if node_output_schema and isinstance(node_output_schema, dict) and node_output_schema:
                    try:
                        parsed = json.loads(r.content)
                        missing = [k for k in node_output_schema if k not in parsed]
                        if missing:
                            results[nid] = json.dumps({"error": f"节点 [{nid}] 输出不符合 schema，缺少字段: {missing}", "partial": r.content}, ensure_ascii=False)
                        else:
                            results[nid] = json.dumps(parsed, ensure_ascii=False)
                    except json.JSONDecodeError:
                        results[nid] = json.dumps({"error": f"节点 [{nid}] 输出不是有效 JSON", "partial": r.content}, ensure_ascii=False)
                else:
                    results[nid] = r.content
    
    for nid in [n["id"] for n in nodes]:
        t = _th.Thread(target=_run_node, args=(nid,))
        t.start(); threads.append(t)
    for t in threads:
        t.join()


def execute_skill_graph(agent, user_input):
    """执行 Skill DAG，支持并行、条件路由、故障隔离、模型分层"""
    skill_def = getattr(agent, "_skill_def", None)
    if not skill_def:
        return json.dumps({"error": "No skill loaded"})
    nodes, edges = skill_def.get("nodes", []), skill_def.get("edges", [])
    results = {"__input__": user_input}
    
    # 拓扑排序分层
    ids = [n["id"] for n in nodes]
    indeg = {i: 0 for i in ids}
    adj = {i: [] for i in ids}
    for e in edges:
        if e["from"] in adj and e["to"] in indeg:
            adj[e["from"]].append(e["to"])
            indeg[e["to"]] += 1
    for n in nodes:
        for s in n.get("input_from", []):
            if s in adj and n["id"] in indeg and n["id"] not in adj[s]:
                adj[s].append(n["id"]); indeg[n["id"]] += 1
    
    # 分层：每次取出当前入度为 0 的节点并行执行
    remaining = set(ids)
    current_indeg = dict(indeg)
    while remaining:
        ready = [nid for nid in remaining if current_indeg.get(nid, 0) == 0]
        if not ready:
            # 环或孤立节点，逐个处理
            ready = list(remaining)[:1]
        # 并行执行本层节点
        ready_nodes = [n for n in nodes if n["id"] in ready]
        _parallel_run_nodes(agent, ready_nodes, results, edges)
        # 从剩余集合移除并更新入度
        for nid in ready:
            remaining.discard(nid)
            for nb in adj.get(nid, []):
                if nb in current_indeg:
                    current_indeg[nb] -= 1
    
    # 找最终输出节点（没有出边的节点，取其第一个非空结果）
    has_out = set()
    for e in edges:
        has_out.add(e["from"])
    sinks = [nid for nid in ids if nid not in has_out]
    for sink in sinks:
        val = results.get(sink)
        if val and val != "__NULL__":
            return val
    return json.dumps({"ok": True, "results": {k: v for k, v in results.items() if v is not None}}, ensure_ascii=False)
