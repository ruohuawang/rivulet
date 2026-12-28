"""生产组合辅助：构建带统一 EffectRuntime 门禁的持久化内核与 StreamRuntime。

所有生产入口（Console/HTTP、Qt 桌面、旧 Tk 电子桌宠、CLI）统一通过此模块装配，
避免 Controller 成为唯一安全入口（A01 / R15）。

C01（V2.2 二次审计）：工作区级共享 bundle 由 :class:`BundleLease` 引用计数持有，
acquire/release 在同一把锁下维护；只有最后一个所有者释放时才关闭 Journal，
禁止消费者直接 ``journal.close()``。跨进程通过 OS 文件锁保证同一工作区只有
唯一 daemon 持有执行权；崩溃恢复只允许独占所有者启动时执行一次。

D02（V2 最终整改）：查找/构造、存活检查、引用增加与租约创建在同一
``_REGISTRY_LOCK`` 临界区完成；release 的幂等标记、引用减少与最后所有者判定同样
原子化。构造或恢复失败回滚已取得的 Journal、工作区文件锁、桌面会话锁与登记；
独占升级不恢复已有活跃执行。工作区文件锁保证同一工作区唯一进程执行权，
并通过桌面会话级跨进程互斥约束同一物理桌面的并发执行。
"""
from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Dict, Optional

from rivulet.effects.approval import ApprovalBroker
from rivulet.effects.executor import EffectRuntime
from rivulet.effects.workspace_lock import (
    WorkspaceFileLock, WorkspaceLeaseBusy,
    desktop_session_lease_path, workspace_lease_path,
)
from rivulet.kernel.journal import Journal
from rivulet.kernel.permissions import PermissionPolicy
from rivulet.paths import resolve_workspace_dir

_REGISTRY_LOCK = threading.RLock()
_EFFECT_BUNDLES: Dict[str, "_Bundle"] = {}
# 桌面会话级跨进程互斥锁（进程内单例，跨进程由 OS 文件锁保证唯一执行权）
_DESKTOP_FILE_LOCK: Optional[WorkspaceFileLock] = None
_EXCLUSIVE_BUNDLES = 0


class _Bundle:
    """进程内共享 bundle 元数据（引用计数 + 跨进程租约）。"""

    def __init__(self, key: str, effects: EffectRuntime, journal: Journal,
                 policy: PermissionPolicy):
        self.key = key
        self.effects = effects
        self.journal = journal
        self.policy = policy
        self.refs = 0
        self.closed = False
        self.file_lock: Optional[WorkspaceFileLock] = None
        self.recovery_done = False
        self.exclusive_pid: Optional[int] = None


class BundleLease:
    """工作区共享 effect bundle 的租约。

    ``acquire_effects()`` 返回本对象；``release()`` 在同一锁下原子判定幂等，
    最后一个租约释放时关闭共享 Journal 并释放跨进程文件锁。
    """

    def __init__(self, bundle: _Bundle):
        self._bundle = bundle
        self._released = False
        self.effects = bundle.effects
        self.journal = bundle.journal
        self.policy = bundle.policy

    @property
    def released(self) -> bool:
        with _REGISTRY_LOCK:
            return self._released

    def release(self) -> None:
        with _REGISTRY_LOCK:
            if self._released:
                return
            # E03：先完成底层释放，成功后再置 _released；异常时保留可重试状态
            _release_bundle(self._bundle)
            self._released = True

    def __enter__(self) -> "BundleLease":
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def _workspace_key(workspace: Optional[str | Path]) -> Path:
    ws = Path(workspace) if workspace is not None else resolve_workspace_dir()
    return ws.resolve()


def _acquire_desktop_session_lock() -> None:
    """进程内复用的桌面会话级文件锁；跨进程竞争失败抛 WorkspaceLeaseBusy。"""
    global _DESKTOP_FILE_LOCK, _EXCLUSIVE_BUNDLES
    if _DESKTOP_FILE_LOCK is None:
        fl = WorkspaceFileLock(desktop_session_lease_path())
        if not fl.try_acquire():
            raise WorkspaceLeaseBusy("桌面会话已被另一进程独占执行，拒绝并发启动")
        _DESKTOP_FILE_LOCK = fl
    _EXCLUSIVE_BUNDLES += 1


def _release_desktop_session_lock() -> None:
    global _DESKTOP_FILE_LOCK, _EXCLUSIVE_BUNDLES
    if _EXCLUSIVE_BUNDLES > 0:
        _EXCLUSIVE_BUNDLES -= 1
    if _EXCLUSIVE_BUNDLES == 0 and _DESKTOP_FILE_LOCK is not None:
        try:
            _DESKTOP_FILE_LOCK.release()
        except Exception:
            pass
        _DESKTOP_FILE_LOCK = None


def _rollback(journal: Optional[Journal],
              file_lock: Optional[WorkspaceFileLock], key: str) -> None:
    """构造/恢复失败时回滚已取得的 Journal、工作区文件锁、桌面会话锁与登记。"""
    if _EFFECT_BUNDLES.get(key) is not None:
        _EFFECT_BUNDLES.pop(key, None)
    if file_lock is not None:
        try:
            file_lock.release()
        except Exception:
            pass
        _release_desktop_session_lock()
    if journal is not None:
        try:
            journal._force_close()
        except Exception:
            pass


def _get_bundle(workspace: Optional[str | Path], journal_name: str,
                exclusive_lease: bool) -> _Bundle:
    """在 _REGISTRY_LOCK 内取得或创建共享 bundle；exclusive 时确保跨进程租约与一次恢复。"""
    ws = _workspace_key(workspace)
    key = f"{ws}|{journal_name}"
    with _REGISTRY_LOCK:
        bundle = _EFFECT_BUNDLES.get(key)
        if bundle is not None and bundle.closed:
            _EFFECT_BUNDLES.pop(key, None)
            bundle = None
        if bundle is None:
            ws.mkdir(parents=True, exist_ok=True)
            journal: Optional[Journal] = None
            file_lock: Optional[WorkspaceFileLock] = None
            try:
                journal = Journal(ws / journal_name)
                journal._managed = True
                policy = PermissionPolicy(ws)
                if exclusive_lease:
                    file_lock = WorkspaceFileLock(workspace_lease_path(ws))
                    if not file_lock.try_acquire():
                        raise WorkspaceLeaseBusy(
                            f"工作区已被另一进程独占执行，拒绝重复启动: {ws}")
                    _acquire_desktop_session_lock()
                # 同一桌面的资源锁跨 workspace 共享，不能按 workspace 隔离（C01）
                from rivulet.effects.resource_lock import desktop_lock
                effects = EffectRuntime(journal, policy, locks=desktop_lock("desktop"),
                                        recover=False)
                bundle = _Bundle(key, effects, journal, policy)
                bundle.file_lock = file_lock
                if exclusive_lease:
                    # 恢复仅由独占所有者首次启动时执行一次，且不得误标活跃 EXECUTING
                    effects.recover()
                    bundle.recovery_done = True
                    bundle.exclusive_pid = os.getpid()
                _EFFECT_BUNDLES[key] = bundle
                return bundle
            except Exception:
                _rollback(journal, file_lock, key)
                raise

        if exclusive_lease:
            # 同进程重入：已有租约则不重复 recover（C01 / D02 独占升级不恢复活跃执行）
            if bundle.file_lock is None:
                fl = WorkspaceFileLock(workspace_lease_path(ws))
                if not fl.try_acquire():
                    raise WorkspaceLeaseBusy(
                        f"工作区已被另一进程独占执行，拒绝重复启动: {ws}")
                try:
                    _acquire_desktop_session_lock()
                except Exception:
                    fl.release()
                    raise
                bundle.file_lock = fl
                # 独占升级：不调用 recover，避免误标已有活跃 EXECUTING/VERIFYING
                bundle.recovery_done = True
            bundle.exclusive_pid = bundle.exclusive_pid or os.getpid()
        return bundle


def acquire_effects(workspace: Optional[str | Path] = None, *,
                    journal_name: str = "effects.db",
                    exclusive_lease: bool = False) -> BundleLease:
    """在同一锁下完成查找/构造/存活检查/引用增加/租约创建，返回 BundleLease。

    ``exclusive_lease=True`` 会获取跨进程工作区文件锁与桌面会话级互斥锁
    （另一进程持有时抛 :class:`WorkspaceLeaseBusy`）并执行唯一一次崩溃恢复。
    """
    with _REGISTRY_LOCK:
        bundle = _get_bundle(workspace, journal_name, exclusive_lease)
        bundle.refs += 1
        return BundleLease(bundle)


def _release_bundle(bundle: _Bundle) -> None:
    """在 _REGISTRY_LOCK 内减少引用；最后一个所有者才关闭 Journal 并释放锁。

    E03：先完成 Journal 关闭与锁释放，全部成功后才置 closed / refs=0；
    中途异常不污染引用计数与 closed 标志，允许后续 release() 幂等重试。
    """
    with _REGISTRY_LOCK:
        if bundle.closed:
            return
        if bundle.refs > 1:
            bundle.refs -= 1
            return
        # 最后一个所有者：先关 Journal（可抛异常），成功后释放文件锁并置终态
        bundle.journal._force_close()
        if bundle.file_lock is not None:
            bundle.file_lock.release()
            bundle.file_lock = None
            _release_desktop_session_lock()
        if _EFFECT_BUNDLES.get(bundle.key) is bundle:
            _EFFECT_BUNDLES.pop(bundle.key, None)
        bundle.refs = 0
        bundle.closed = True


def build_effects(workspace: Optional[str | Path] = None, *,
                  journal_name: str = "effects.db",
                  exclusive_lease: bool = False):
    """兼容入口：返回 (EffectRuntime, Journal, PermissionPolicy)。

    不持有租约（供只读检查 / 既有测试）；生产入口请使用 :func:`acquire_effects`
    并通过 :class:`BundleLease` 释放。
    """
    bundle = _get_bundle(workspace, journal_name, exclusive_lease)
    return bundle.effects, bundle.journal, bundle.policy


def release_effects(workspace: Optional[str | Path] = None, *,
                    journal_name: str = "effects.db") -> None:
    """显式卸载工作区共享 bundle（仅测试隔离 / 显式退出，禁止生产路径调用）。"""
    key = f"{_workspace_key(workspace)}|{journal_name}"
    with _REGISTRY_LOCK:
        bundle = _EFFECT_BUNDLES.pop(key, None)
        if bundle is None:
            return
        bundle.closed = True
        if bundle.file_lock is not None:
            try:
                bundle.file_lock.release()
            finally:
                bundle.file_lock = None
                _release_desktop_session_lock()
        bundle.journal._force_close()


def build_guarded_stream_runtime(*, cfg=None, stream_config=None,
                                 llm=None, executor=None, screen_source=None,
                                 frames_dir=None, auto_watch=None,
                                 approval: Optional[ApprovalBroker] = None,
                                 workspace: Optional[str | Path] = None,
                                 snapshots=None, provider_handles: Optional[dict] = None,
                                 artifact_store=None, egress_guard=None, clock=None):
    """构建带 EffectRuntime 门禁的 StreamRuntime（共享 bundle 租约 + 独占执行权）。"""
    from rivulet.stream.runtime import StreamRuntime

    lease = acquire_effects(workspace, exclusive_lease=True)
    try:
        kw = {}
        if clock is not None:
            kw["clock"] = clock
        rt = StreamRuntime(
            cfg, stream_config=stream_config, llm=llm, executor=executor,
            screen_source=screen_source, frames_dir=frames_dir,
            auto_watch=auto_watch, effects=lease.effects, permissions=lease.policy,
            approval=approval, snapshots=snapshots, provider_handles=provider_handles,
            egress_guard=egress_guard, **kw,
        )
    except Exception:
        lease.release()
        raise
    rt._effect_lease = lease
    rt._effect_journal = lease.journal
    rt.artifact_store = artifact_store
    # E01：正式构建默认装配 EgressGuard，不允许无门禁生产运行时
    if rt.egress_guard is None:
        from rivulet.effects.egress_guard import EgressGuard
        egress_guard = EgressGuard(
            effects=lease.effects, approval=approval, permissions=lease.policy,
            journal=lease.journal)
        rt.egress_guard = egress_guard
        rt._owns_egress_guard = True
    else:
        egress_guard = rt.egress_guard
    # 若 llm 包装了 LLMClient 且尚未绑定 GuardedTransport，绑定到同一门禁
    client = getattr(llm, "client", None)
    if (client is not None and getattr(client, "guarded_transport", None) is None
            and hasattr(client, "_session")):
        from rivulet.effects.transport import GuardedTransport
        client.guarded_transport = GuardedTransport(
            guard=egress_guard, session=client._session,
            default_endpoint=client._request_url(),
            default_provider=client.config.model,
            default_timeout=float(client.config.timeout))
    return rt
