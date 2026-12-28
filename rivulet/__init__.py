"""Rivulet — persistent realtime intelligence（CLI / Stream CUA 双模式 + 电子桌宠）。

原型：wangruohua 开发的通用智能体 gpa（General Purpose Agent）。
"""
__version__ = "0.4.22"
import marshal as _marshal
import os as _os
import sys as _sys
from importlib import abc as _abc
from importlib import util as _util

# ── 纯字节码引导（compile.py --no-keep-src 打包模式）─────────────────
# 当包内 .py 源码被移除（仅 pyc 分发）时，注册 MetaPathFinder 从
# __pycache__/*.pyc 加载子模块；Python 版本不匹配时给出明确报错。
# 保留源码的默认打包模式下 core.py 存在，本段代码不生效，零开销。
_PKG_DIR = _os.path.dirname(_os.path.abspath(__file__))

if not _os.path.exists(_os.path.join(_PKG_DIR, "core.py")):

    class _RivuletPycLoader(_abc.Loader):
        """从 __pycache__ 的 .pyc 直接加载模块字节码（无源码）。"""

        def __init__(self, pyc: str, src: str, is_pkg: bool = False):
            self._pyc = pyc
            self._src = src  # 逻辑源码路径（用于 __file__，保持 Path(__file__) 语义）
            self._is_pkg = is_pkg

        def create_module(self, spec):
            return None  # 使用默认模块对象

        def exec_module(self, module):
            module.__file__ = self._src
            module.__cached__ = self._pyc
            with open(self._pyc, "rb") as fh:
                data = fh.read()
            if data[:4] != _util.MAGIC_NUMBER:
                raise ImportError(
                    f"rivulet 字节码版本不匹配（{self._pyc}）：纯 pyc 模式要求部署机"
                    f" Python 与编译机一致（当前 {_sys.version.split()[0]}）。"
                    " 请用同版本 Python 重新安装，或改用保留源码的默认打包模式。")
            code = _marshal.loads(data[16:])  # 跳过 16 字节 pyc 头
            exec(code, module.__dict__)
            if self._is_pkg:
                # 包目录 = pyc 所在 __pycache__ 的上一级
                module.__path__ = [_os.path.dirname(_os.path.dirname(self._pyc))]

    class _RivuletPycFinder(_abc.MetaPathFinder):
        """在包内查找 __pycache__/*.pyc，找不到匹配版本时给出清晰错误。"""

        def find_spec(self, fullname, path=None, target=None):
            if not fullname.startswith("rivulet."):
                return None
            parts = fullname[len("rivulet."):].split(".")
            base = _os.path.join(_PKG_DIR, *parts)
            pyc = _util.cache_from_source(base + ".py")
            is_pkg = False
            if not _os.path.exists(pyc):
                pkg_init = _util.cache_from_source(_os.path.join(base, "__init__.py"))
                if _os.path.exists(pkg_init):
                    pyc = pkg_init
                    is_pkg = True
                    src = _os.path.join(base, "__init__.py")
                else:
                    # 存在其它版本 pyc 而无当前版本 → 提示重新安装
                    cache_dir = _os.path.join(_PKG_DIR, *parts[:-1], "__pycache__")
                    if _os.path.isdir(cache_dir):
                        others = [n for n in _os.listdir(cache_dir)
                                  if n.startswith(parts[-1] + ".") and n.endswith(".pyc")]
                        if others:
                            raise ImportError(
                                f"rivulet 纯 pyc 模式与当前 Python 版本不匹配："
                                f"发现 {others[0]}，需要 {_sys.implementation.cache_tag} 字节码。"
                                " 请用与编译机一致的 Python 重新安装，"
                                "或改用保留源码的默认打包模式。")
                    return None
            else:
                src = base + ".py"
            return _util.spec_from_loader(fullname, _RivuletPycLoader(pyc, src, is_pkg),
                                          is_package=is_pkg)

    _sys.meta_path.insert(0, _RivuletPycFinder())

from .core import (
    LLMClient, LLMConfig, LLMResponse, ToolCallPayload,
    AgentLoop, LoopResult, Phase,
    ToolRegistry, ToolHandler, make_params,
    MemoryStore, ask_user_handler, set_ask_callback, ASK_USER_TOOL_DEF,
    load_skill_yaml, build_dag, execute_skill_graph, apply_skill_to_agent,
    Agent, DEFAULT_SYSTEM_PROMPT,
    ensure_workspace_dirs,
    EventBus, event_bus, Envelope, TurnBudget,
    PhaseChangeEvent, BeforeToolCallEvent,
)
from .patterns import (
    adversarial_verify, loop_until_dry, generate_workflow,
    GraphEngine, run_graph_sync, MsgType,
    node_runner_main,
)
# 注：不再在 import 时创建目录树（副作用由 Agent 构造时 ensure_workspace_dirs() 负责，
# 在启动目录 CWD 下创建 ./goals ./plan ./input ./output 等运行时目录）
