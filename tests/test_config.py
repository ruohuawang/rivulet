"""配置分层 / 环境变量覆盖 / init·doctor·config 子命令 / 工作区解析 测试（全部隔离在临时目录）。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from rivulet import conf, paths

_ENV_KEYS = ("RIVULET_CONFIG", "RIVULET_WORKSPACE", "RIVULET_API_KEY", "RIVULET_BASE_URL",
             "RIVULET_MODEL", "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL")


def _clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if k not in _ENV_KEYS}
    env.update(extra)
    return mock.patch.dict(os.environ, env, clear=True)


class TestPaths(unittest.TestCase):
    def test_user_config_dir_layout(self):
        with tempfile.TemporaryDirectory() as td, _clean_env(APPDATA=td, XDG_CONFIG_HOME=td):
            p = paths.user_config_path()
            self.assertEqual(p.name, "config.yaml")
            self.assertEqual(p.parent.name, "rivulet")
            self.assertTrue(str(p).startswith(td))
            self.assertTrue(str(p).replace("\\", "/").startswith(td.replace("\\", "/")))

    def test_config_path_precedence(self):
        with tempfile.TemporaryDirectory() as td, _clean_env(RIVULET_CONFIG=str(Path(td) / "x.yaml")):
            self.assertEqual(paths.resolve_config_path(), Path(td) / "x.yaml")
            self.assertEqual(paths.resolve_config_path(str(Path(td) / "y.yaml")), Path(td) / "y.yaml")

    def test_workspace_env(self):
        with tempfile.TemporaryDirectory() as td, _clean_env(RIVULET_WORKSPACE=td):
            self.assertEqual(paths.resolve_workspace_dir(), Path(td))
        with _clean_env():
            self.assertEqual(paths.resolve_workspace_dir(), Path.home() / "rivulet-workspace")

    def test_core_workspace_root_function(self):
        from rivulet.core import resolve_workspace_root
        with tempfile.TemporaryDirectory() as td, _clean_env(RIVULET_WORKSPACE=td):
            self.assertEqual(resolve_workspace_root(), Path(td))


class TestConfigLayering(unittest.TestCase):
    def test_seed_user_config_from_example(self):
        with tempfile.TemporaryDirectory() as td, _clean_env(APPDATA=td, XDG_CONFIG_HOME=td):
            target = paths.user_config_path()
            self.assertFalse(target.exists())
            p = conf.ensure_user_config()
            self.assertEqual(p, target)
            self.assertTrue(target.exists())
            text = target.read_text(encoding="utf-8")
            self.assertIn("stream:", text)
            self.assertIn('api_key: ""', text)  # 模板不含真实密钥
            # 不覆盖已有文件
            target.write_text("llm: {mode: default, model: x}\n", encoding="utf-8")
            self.assertEqual(conf.ensure_user_config(), target)
            self.assertIn("model: x", target.read_text(encoding="utf-8"))

    def test_load_cfg_seeds_on_first_run(self):
        with tempfile.TemporaryDirectory() as td, _clean_env(APPDATA=td, XDG_CONFIG_HOME=td):
            cfg = conf.load_cfg()
            self.assertIn("stream", cfg)
            self.assertTrue(paths.user_config_path().exists())
            self.assertEqual(conf.config_source()[1], "user")

    def test_load_cfg_explicit_and_env_missing(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "my.yaml"
            f.write_text("llm:\n  mode: default\n  model: a\n  models:\n    a: {base_url: 'http://x', api_key: 'k1', model: 'm1'}\n",
                         encoding="utf-8")
            with _clean_env(RIVULET_CONFIG=str(f)):
                cfg = conf.load_cfg()
                self.assertEqual(cfg["llm"]["model"], "a")
                self.assertEqual(conf.config_source()[1], "env")
            with _clean_env(RIVULET_CONFIG=str(Path(td) / "missing.yaml")):
                # 文件不存在时不静默用默认值，而是回退示例模板
                cfg = conf.load_cfg()
                self.assertIn("stream", cfg)
                self.assertEqual(conf.config_source()[1], "env-missing")

    def test_config_set_and_get_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "sub" / "config.yaml"
            conf._config_set("llm.models.deepseek.api_key", "sk-abc", f)
            conf._config_set("stream.max_steps", "7", f)
            conf._config_set("stream.reflect", "false", f)
            self.assertEqual(conf._config_get("llm.models.deepseek.api_key", f), "sk-abc")
            self.assertEqual(conf._config_get("stream.max_steps", f), 7)
            self.assertIs(conf._config_get("stream.reflect", f), False)
            self.assertIsNone(conf._config_get("no.such.key", f))


class TestEnvOverrides(unittest.TestCase):
    def _cfg(self):
        return {
            "llm": {"mode": "default", "model": "deepseek", "models": {
                "deepseek": {"base_url": "https://api.deepseek.com", "api_key": "file-key",
                             "model": "deepseek-chat", "temperature": 1},
            }},
            "stream": {"max_steps": 5},
        }

    def test_no_env_keeps_cfg(self):
        with _clean_env():
            cfg = self._cfg()
            self.assertIs(conf.apply_env_overrides(cfg), cfg)
            self.assertFalse(conf.has_env_overrides())

    def test_env_api_key_and_model(self):
        with _clean_env(RIVULET_API_KEY="env-key", RIVULET_MODEL="my-model", RIVULET_BASE_URL="https://env.test/v1"):
            cfg = conf._read_yaml(conf.EXAMPLE_CONFIG)
            eff = conf.apply_env_overrides(cfg)
            self.assertEqual(eff["llm"]["mode"], "default")
            self.assertEqual(eff["llm"]["model"], "env")
            entry = eff["llm"]["models"]["env"]
            self.assertEqual(entry["api_key"], "env-key")
            self.assertEqual(entry["base_url"], "https://env.test/v1")
            self.assertEqual(entry["model"], "my-model")
            llm = conf.build_llm(cfg)
            self.assertEqual((llm.api_key, llm.base_url, llm.model), ("env-key", "https://env.test/v1", "my-model"))
            info = conf.active_model_info(eff)
            self.assertEqual(info["alias"], "env")
            self.assertTrue(info["env"])
            # 入参不被修改
            self.assertEqual(cfg["llm"]["model"], "deepseek")

    def test_env_partial_inherits_active_model(self):
        cfg = self._cfg()
        with _clean_env(RIVULET_API_KEY="env-key"):
            eff = conf.apply_env_overrides(cfg)
            entry = eff["llm"]["models"]["env"]
            self.assertEqual(entry["base_url"], "https://api.deepseek.com")
            self.assertEqual(entry["model"], "deepseek-chat")
            self.assertEqual(entry["api_key"], "env-key")

    def test_openai_fallback_and_rivulet_priority(self):
        cfg = self._cfg()
        with _clean_env(OPENAI_API_KEY="oai-key", OPENAI_MODEL="gpt-x"):
            ov = conf.env_overrides()
            self.assertEqual((ov["api_key"], ov["model"]), ("oai-key", "gpt-x"))
            self.assertEqual(conf.build_llm(cfg).api_key, "oai-key")
        with _clean_env(OPENAI_API_KEY="oai-key", RIVULET_API_KEY="riv-key"):
            self.assertEqual(conf.env_overrides()["api_key"], "riv-key")

    def test_env_forces_default_over_inner_mode(self):
        cfg = {
            "llm": {"mode": "inner", "model": "x", "models": {}},
            "llm-inner": {"models": {"x": {"api_base": "http://inner", "model_name": "m", "api-key": "ik"}}},
        }
        with _clean_env(RIVULET_API_KEY="env-key"):
            eff = conf.apply_env_overrides(cfg)
            self.assertEqual(conf._cfg_mode(eff), "default")
            self.assertEqual(eff["llm"]["model"], "env")

    def test_masking(self):
        pub = conf._cfg_public({"llm": {"models": {"a": {"api_key": "sk-secret", "model": "m", "api-key": "k"}}},
                                "headers": {"Authorization": "Bearer z"}, "empty": ""})
        self.assertEqual(pub["llm"]["models"]["a"]["api_key"], "***")
        self.assertEqual(pub["llm"]["models"]["a"]["api-key"], "***")
        self.assertEqual(pub["headers"]["Authorization"], "***")
        self.assertEqual(pub["llm"]["models"]["a"]["model"], "m")
        self.assertEqual(pub["empty"], "")


class TestCommands(unittest.TestCase):
    def test_init_non_interactive(self):
        from rivulet.commands import cmd_init
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "config.yaml"
            args = SimpleNamespace(provider="deepseek", api_key="sk-test-123456", base_url=None, model=None,
                                   alias="ds", config=str(f), non_interactive=True, force=False)
            buf = io.StringIO()
            with _clean_env(), contextlib.redirect_stdout(buf):
                rc = cmd_init(args)
            self.assertEqual(rc, 0)
            self.assertTrue(f.exists())
            text = f.read_text(encoding="utf-8")
            self.assertIn("api_key: sk-test-123456", text)
            self.assertNotIn("sk-test-123456", buf.getvalue())  # 输出脱敏
            cfg = conf.load_cfg(f)
            self.assertEqual(cfg["llm"]["mode"], "default")
            self.assertEqual(cfg["llm"]["model"], "ds")
            self.assertEqual(cfg["llm"]["models"]["ds"]["model"], "deepseek-chat")
            self.assertEqual(cfg["llm"]["models"]["ds"]["base_url"], "https://api.deepseek.com")
            self.assertIn("stream", cfg)
            # 再次 init 换别名：保留原模型条目
            args2 = SimpleNamespace(provider="openai", api_key="sk-oai-000000", base_url=None, model=None,
                                    alias="oai", config=str(f), non_interactive=True, force=False)
            with _clean_env(), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cmd_init(args2), 0)
            cfg2 = conf.load_cfg(f)
            self.assertIn("ds", cfg2["llm"]["models"])
            self.assertIn("oai", cfg2["llm"]["models"])
            self.assertEqual(cfg2["llm"]["model"], "oai")

    def test_init_custom_requires_url_model(self):
        from rivulet.commands import cmd_init
        with tempfile.TemporaryDirectory() as td:
            args = SimpleNamespace(provider="custom", api_key="k", base_url=None, model=None,
                                   alias=None, config=str(Path(td) / "c.yaml"), non_interactive=True, force=False)
            with _clean_env(), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cmd_init(args), 2)

    def test_doctor_ok_with_env(self):
        from rivulet.commands import run_doctor
        with tempfile.TemporaryDirectory() as td, _clean_env(
                RIVULET_CONFIG=str(Path(td) / "cfg.yaml"),
                RIVULET_WORKSPACE=str(Path(td) / "ws"),
                RIVULET_API_KEY="sk-doctor-test", RIVULET_BASE_URL="https://example.test/v1",
                RIVULET_MODEL="m-test"):
            (Path(td) / "cfg.yaml").write_text(conf.EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            rows, _ = run_doctor(ping=False)
            by = {r["name"]: r for r in rows}
            self.assertEqual(by["激活模型"]["status"], "ok")
            self.assertIn("环境变量覆盖", by["激活模型"]["detail"])
            self.assertNotIn("sk-doctor-test", by["激活模型"]["detail"])
            self.assertEqual(by["环境变量"]["status"], "ok")
            self.assertEqual(by["工作区"]["status"], "ok")
            self.assertEqual(by["核心依赖"]["status"], "ok")
            self.assertEqual(by["Python"]["status"], "ok")

    def test_doctor_missing_key_fails(self):
        from rivulet.commands import run_doctor
        with tempfile.TemporaryDirectory() as td, _clean_env(
                RIVULET_CONFIG=str(Path(td) / "cfg.yaml"),
                RIVULET_WORKSPACE=str(Path(td) / "ws")):
            (Path(td) / "cfg.yaml").write_text(conf.EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            rows, _ = run_doctor(ping=False)
            by = {r["name"]: r for r in rows}
            self.assertEqual(by["激活模型"]["status"], "fail")
            self.assertIn("未设置", by["激活模型"]["detail"])
            self.assertIn("rivulet init", by["激活模型"]["detail"])

    def test_config_subcommands_via_entry(self):
        from rivulet.entry import main
        with tempfile.TemporaryDirectory() as td, _clean_env(
                RIVULET_CONFIG=str(Path(td) / "cfg.yaml"),
                RIVULET_WORKSPACE=str(Path(td) / "ws")):
            f = Path(td) / "cfg.yaml"
            f.write_text(conf.EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main(["config", "set", "llm.models.deepseek.api_key", "sk-secret-xyz"]), 0)
            self.assertIn("llm.models.deepseek.api_key = ***", out.getvalue())
            self.assertIn("sk-secret-xyz", f.read_text(encoding="utf-8"))

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main(["config", "get", "llm.models.deepseek.api_key"]), 0)
            self.assertEqual(out.getvalue().strip(), "***")

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main(["config", "show", "--json"]), 0)
            shown = json.loads(out.getvalue())
            self.assertEqual(shown["llm"]["models"]["deepseek"]["api_key"], "***")

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main(["config", "path"]), 0)
            self.assertIn(str(f), out.getvalue())
            self.assertIn(str(Path(td) / "ws"), out.getvalue())

    def test_parser_new_subcommands(self):
        from rivulet.entry import build_parser
        p = build_parser()
        a = p.parse_args(["init", "--provider", "openai", "--api-key", "k", "--non-interactive"])
        self.assertEqual((a.command, a.provider, a.api_key, a.non_interactive), ("init", "openai", "k", True))
        a = p.parse_args(["doctor", "--ping", "--timeout", "3", "--json"])
        self.assertEqual((a.command, a.ping, a.timeout, a.json), ("doctor", True, 3.0, True))
        a = p.parse_args(["config", "set", "a.b", "v1", "v2"])
        self.assertEqual((a.command, a.config_action, a.key, a.value), ("config", "set", "a.b", ["v1", "v2"]))
        a = p.parse_args(["config", "path"])
        self.assertEqual((a.command, a.config_action), ("config", "path"))


class TestModeNaming(unittest.TestCase):
    def test_default_canonical_and_outer_legacy_alias(self):
        cfg = {"llm": {"mode": "default", "model": "a", "models": {
            "a": {"base_url": "https://x", "api_key": "k", "model": "m"}}}}
        self.assertEqual(conf._cfg_mode(cfg), "default")
        self.assertEqual(conf._model_target_alias(cfg, "default")[0], "default")
        self.assertEqual(conf.active_model_info(cfg)["label"], "default/a")
        # 旧值 outer 归一化为 default
        legacy = dict(cfg, llm=dict(cfg["llm"], mode="outer"))
        self.assertEqual(conf._cfg_mode(legacy), "default")
        self.assertEqual(conf._model_target_alias(legacy, "outer")[0], "default")
        self.assertEqual(conf.active_model_info(legacy)["mode"], "default")
        with self.assertRaises(ValueError):
            conf._model_target_alias(cfg, "bogus")


class TestPromptWorkspace(unittest.TestCase):
    def test_placeholder_replaced(self):
        from rivulet.core import Agent, DEFAULT_SYSTEM_PROMPT, WORKSPACE_ROOT
        self.assertNotIn("gpa/", DEFAULT_SYSTEM_PROMPT)
        a = Agent.__new__(Agent)
        a.session_id = None
        a.system_prompt = DEFAULT_SYSTEM_PROMPT
        text = a._format_system_prompt()
        self.assertNotIn("{{WORKSPACE}}", text)
        self.assertIn(str(WORKSPACE_ROOT), text)
        self.assertIn(f"{WORKSPACE_ROOT}/output/", text)


if __name__ == "__main__":
    unittest.main()
