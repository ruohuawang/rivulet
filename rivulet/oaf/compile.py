"""compile.py — 将 OAF 部署包构建为 wheel（.whl）文件

用法（在 rivulet/oaf/ 目录下）：
    python compile.py                # 自动从 *_oaf.yaml 文件名推断包名（如 {NAME}_oaf.yaml → {NAME}）
    python compile.py --name ticket  # 显式指定包名（任务英文名）

流程：
  1. 确定包名 name（任务名）：--name 参数 > 目录内 *_oaf.yaml 文件名推断 > 模板默认
  2. pyproject.toml 是通用模板：包名以宏 {NAME} 表示（第一行声明），
     构建时先替换 {NAME} 为真实包名，再读取 name / version / description；
     config.yaml 内的 {NAME} 宏同步替换（如 oaf 字段）
  3. 按 PEP 427 构造 wheel（纯 zip，无需 wheel/pip 联网）：
       core_lite.py / cli_lite.py           → wheel 根（模块）
       config.yaml / {name}_oaf.yaml        → wheel 根（运行时自动查找）
  4. 输出 dist/{name}-{version}-py3-none-any.whl

部署（目标机）：
  pip install dist/<name>-*.whl        # 安装（含 <name> 命令入口）
  <name>                              # 直接唤起对话（自动查找 *_oaf.yaml）
  <name> --oaf <name>_oaf.yaml --query "..."    # 单次执行
  <name> --oaf <name>_oaf.yaml --serve --port 8888   # REST API 服务
"""
import argparse
import base64
import hashlib
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# 包名宏：pyproject.toml 模板中所有出现处代表包名（第一行声明）
NAME_MACRO = "{NAME}"


def resolve_name(arg_name: str = "") -> str:
    """确定包名：--name 参数 > *_oaf.yaml 文件名推断 > 模板内宏默认值。"""
    if arg_name.strip():
        return arg_name.strip()
    oafs = sorted(ROOT.glob("*_oaf.yaml"))
    if oafs:
        return oafs[0].stem[:-len("_oaf")]
    pf = ROOT / "pyproject.toml"
    if pf.exists():
        m = re.search(r'^\s*name\s*=\s*"([^"]+)"\s*$',
                      pf.read_text(encoding="utf-8"), re.M)
        if m:
            return m.group(1)
    return "oaf"


def load_pkg_meta(name: str = ""):
    """读取 pyproject.toml 的 name / version / description（TOML 不是 YAML，直接正则）。

    先替换包名宏 {NAME} 为真实包名，再做正则解析。
    """
    pf = ROOT / "pyproject.toml"
    if not pf.exists():
        return name or "oaf", "0.1.0", ""
    text = pf.read_text(encoding="utf-8")
    resolved = name or resolve_name()
    text = text.replace(NAME_MACRO, resolved)
    nm = re.search(r'^\s*name\s*=\s*"([^"]+)"\s*$', text, re.M)
    ver = re.search(r'^\s*version\s*=\s*"([^"]+)"\s*$', text, re.M)
    desc = re.search(r'^\s*description\s*=\s*"([^"]*)"\s*$', text, re.M)
    return (nm.group(1) if nm else resolved,
            ver.group(1) if ver else "0.1.0",
            desc.group(1) if desc else "")


def sha256_b64(data: bytes) -> str:
    """PEP 427 RECORD 用 base64 url-safe SHA256（无填充）。"""
    return base64.urlsafe_b64encode(
        hashlib.sha256(data).digest()).rstrip(b"=").decode()


def parse_deps(text: str) -> list:
    """从 pyproject.toml 提取 dependencies 列表（供 METADATA 写入）。"""
    m = re.search(r'dependencies\s*=\s*\[(.*?)\]', text, re.S)
    if not m:
        return []
    deps = []
    for line in m.group(1).splitlines():
        s = line.strip().rstrip(",")
        if not s:
            continue
        if s.startswith("#"):
            continue
        s = s.strip('"\'')
        if s and s not in deps:
            deps.append(s)
    return deps


def main():
    ap = argparse.ArgumentParser(description="OAF 部署包构建（PEP 427 wheel）")
    ap.add_argument("--name", default="",
                    help="包名/任务英文名（默认从 *_oaf.yaml 文件名推断）")
    args = ap.parse_args()
    name, version, description = load_pkg_meta(args.name)
    if not name or name == NAME_MACRO:
        print("[compile] 错误：无法确定包名。")
        print("  原因：目录内没有 <任务名>_oaf.yaml，且 pyproject.toml 的 name 仍是"
              f" {NAME_MACRO} 宏（当前是模板/示例目录）。")
        print("  解决（任选其一）：")
        print(f"    1) 显式指定任务名：python compile.py --name <任务名>")
        print(f"       （如 --name omni-office；注意依赖需与任务匹配，见 pyproject.toml）")
        print("    2) 在实例化目录中运行：如 output/omni-office/ 已含 omni-office_oaf.yaml")
        print("       与实例化 pyproject.toml，直接 cd 过去执行 python compile.py 即可")
        print("    3) 将示例 yaml 复制为 <任务名>_oaf.yaml（如 cp saas_parallel.yaml")
        print(f"       ticket_oaf.yaml）后重试，或先用 --name 试构建")
        return
    dist = ROOT / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    # PEP 427: wheel 文件名与 dist-info 目录名中 distribution 的 "-" 必须转 "_"
    # （pip 解析 omni-office-0.1.0-*.whl 会误判为 name=omni, version=office）
    whl_name = name.replace("-", "_")
    whl = dist / f"{whl_name}-{version}-py3-none-any.whl"

    # 1. 收集进 wheel 根的文件
    files = {}
    for mod in ("core_lite.py", "cli_lite.py"):
        sp = ROOT / mod
        if sp.exists():
            files[mod] = sp.read_bytes()
        else:
            print(f"[compile] 警告：缺少 {mod}，跳过")
    # 额外顶层 .py 模块（如 office_cli.py）自动打包，随包分发
    for mod in sorted(ROOT.glob("*.py")):
        if mod.name in ("compile.py", "core_lite.py", "cli_lite.py"):
            continue
        if mod.name not in files:
            files[mod.name] = mod.read_bytes()
            print(f"[compile] 打包 {mod.name}")
    for data in ("config.yaml", f"{name}_oaf.yaml"):
        dp = ROOT / data
        if dp.exists():
            if data == "config.yaml":
                # config.yaml 是模板：{NAME} 宏同步替换为真实包名（如 oaf 字段）
                files[data] = dp.read_text(encoding="utf-8") \
                    .replace(NAME_MACRO, name).encode("utf-8")
            else:
                files[data] = dp.read_bytes()
        else:
            print(f"[compile] 警告：缺少 {data}，跳过")
    if "core_lite.py" not in files or "cli_lite.py" not in files:
        print("[compile] 错误：core_lite.py / cli_lite.py 均必须存在")
        return

    info = f"{whl_name}-{version}.dist-info"

    # 2. dist-info 元数据（PEP 427 / 566）——依赖从 pyproject.toml 提取
    pf_text = ""
    pf = ROOT / "pyproject.toml"
    if pf.exists():
        pf_text = pf.read_text(encoding="utf-8")
    deps = parse_deps(pf_text) or ["pyyaml>=6.0", "openai>=1.0"]
    reqs = "".join(f"Requires-Dist: {d}\n" for d in deps)
    metadata = (
        f"Metadata-Version: 2.1\n"
        f"Name: {name}\n"
        f"Version: {version}\n"
        f"Summary: {description}\n"
        f"Requires-Python: >=3.10\n"
        f"{reqs}\n"
    ).encode()
    wheel_meta = (
        "Wheel-Version: 1.0\n"
        "Generator: compile.py (PEP 427)\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n\n"
    ).encode()
    entry_points = f"[console_scripts]\n{name} = cli_lite:main\n\n".encode()

    # 3. 写入 wheel
    with zipfile.ZipFile(whl, "w", zipfile.ZIP_DEFLATED) as z:
        records = []
        for fname, data in files.items():
            z.writestr(fname, data)
            records.append((fname, sha256_b64(data), str(len(data))))
            print(f"[compile] 打包 {fname}")
        for fname, content in [
            (f"{info}/METADATA", metadata),
            (f"{info}/WHEEL", wheel_meta),
            (f"{info}/entry_points.txt", entry_points),
        ]:
            z.writestr(fname, content)
            records.append((fname, sha256_b64(content), str(len(content))))
        # RECORD 自身行不参与哈希
        record_lines = "".join(f"{p},{h},{s}\n" for p, h, s in records)
        record_lines += f"{info}/RECORD,,\n"
        z.writestr(f"{info}/RECORD", record_lines.encode())

    print(f"\n[compile] 构建完成 → {whl}")
    print(f"[compile] 安装: pip install {dist / f'{name}-{version}-py3-none-any.whl'}")
    print(f"[compile] 唤起: {name}   （直接进入对话，自动查找 {name}_oaf.yaml）")


if __name__ == "__main__":
    main()
