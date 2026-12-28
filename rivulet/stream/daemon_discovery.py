"""E05：Daemon 发现文件安全与异常恢复原语。

目标：
* 客户端仅连接可信 loopback，禁止携带令牌重定向到非回环目标；
* 以进程启动身份（PID + 启动时间）+ 跨进程执行租约共同判定旧所有者是否失效，
  避免 PID 复用导致误判；
* 发现文件仅当前用户可访问（Windows ACL / POSIX 0600），写入原子替换；
* 区分认证失败、活进程暂不可达、旧进程已退出、租约竞争四种状态，
  只有在确认旧所有者失效且获得跨进程租约后才允许原子替换发现文件。
"""
from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Optional

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})


def is_loopback_host(host: str) -> bool:
    """仅允许可信回环地址；空值、非回环 IP、通配符一律拒绝。"""
    return str(host or "").strip().lower() in LOOPBACK_HOSTS


def pid_alive(pid: int) -> bool:
    """可靠判定进程是否仍在运行（Windows 用 GetExitCodeProcess，避免 Popen 句柄造成的僵尸假活）。"""
    pid = int(pid or 0)
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            k32.GetExitCodeProcess.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            try:
                code = wintypes.DWORD()
                return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))
                            and code.value == 259)  # STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        except Exception:
            return True  # 保守：判定失败不视为已退出
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False
    except Exception:
        return True


def process_start_identity(pid: int) -> str:
    """返回进程启动身份（用于检测 PID 复用）；不可用返回空串（回退到租约判定）。"""
    pid = int(pid or 0)
    if pid <= 0:
        return ""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.GetProcessTimes.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME)]
            k32.GetProcessTimes.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                return ""
            try:
                ct, et, kt, ut = (wintypes.FILETIME() for _ in range(4))
                if not k32.GetProcessTimes(h, ctypes.byref(ct), ctypes.byref(et),
                                           ctypes.byref(kt), ctypes.byref(ut)):
                    return ""
                lo = (ct.dwLowDateTime << 32) | ct.dwHighDateTime
                return f"win:{lo:016x}"
            finally:
                k32.CloseHandle(h)
        except Exception:
            return ""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        # comm 可能含空格/括号，取最后一个 ')' 之后的字段；starttime 为第 22 字段
        rest = raw.rsplit(") ", 1)[1].split()
        return f"posix:{rest[19]}" if len(rest) > 19 else ""
    except Exception:
        return ""


def _win_current_user_sid() -> Optional[bytes]:
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                         ctypes.POINTER(wintypes.HANDLE)]
        adv.OpenProcessToken.restype = wintypes.BOOL
        adv.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                            ctypes.c_void_p, wintypes.DWORD,
                                            ctypes.POINTER(wintypes.DWORD)]
        adv.GetTokenInformation.restype = wintypes.BOOL
        adv.GetLengthSid.argtypes = [ctypes.c_void_p]
        adv.GetLengthSid.restype = wintypes.DWORD
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        class _SidAndAttrs(ctypes.Structure):
            _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

        class _TokenUser(ctypes.Structure):
            _fields_ = [("User", _SidAndAttrs)]

        tok = wintypes.HANDLE()
        if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(tok)):
            return None
        try:
            needed = wintypes.DWORD()
            adv.GetTokenInformation(tok, 1, None, 0, ctypes.byref(needed))
            buf = ctypes.create_string_buffer(needed.value)
            if not adv.GetTokenInformation(tok, 1, buf, needed.value, ctypes.byref(needed)):
                return None
            tu = ctypes.cast(buf, ctypes.POINTER(_TokenUser)).contents
            n = adv.GetLengthSid(tu.User.Sid)
            return ctypes.string_at(tu.User.Sid, n) if n else None
        finally:
            k32.CloseHandle(tok)
    except Exception:
        return None


def restrict_discovery_file(path: str | Path) -> None:
    """限制发现文件仅当前用户可访问（Windows ACL / POSIX 0600）并校验结果。

    Windows 下设置失败或设置后 ACL 仍不符合最小权限时抛 OSError，
    供启动事务回滚，绝不静默发布权限过宽的发现文件。
    调用方应在原子替换（os.replace）前对临时文件调用本函数。
    """
    p = Path(path)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    if os.name != "nt":
        return
    sid = _win_current_user_sid()
    if not sid:
        raise PermissionError("无法获取当前用户 SID，拒绝发布发现文件")
    import ctypes
    from ctypes import wintypes

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _Trustee(ctypes.Structure):
        _fields_ = [("pMultipleTrustee", ctypes.c_void_p),
                    ("MultipleTrusteeOperation", ctypes.c_int),
                    ("TrusteeForm", ctypes.c_int),
                    ("TrusteeType", ctypes.c_int),
                    ("ptstrName", ctypes.c_void_p)]

    class _ExplicitAccess(ctypes.Structure):
        _fields_ = [("grfAccessPermissions", wintypes.DWORD),
                    ("grfAccessMode", ctypes.c_int),
                    ("grfInheritance", wintypes.DWORD),
                    ("Trustee", _Trustee)]

    adv.SetEntriesInAclW.argtypes = [wintypes.DWORD, ctypes.c_void_p,
                                     ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    adv.SetEntriesInAclW.restype = wintypes.DWORD
    adv.SetNamedSecurityInfoW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_int, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    adv.SetNamedSecurityInfoW.restype = wintypes.DWORD
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    k32.LocalFree.restype = ctypes.c_void_p

    sid_buf = ctypes.create_string_buffer(sid, len(sid))
    ea = _ExplicitAccess()
    ea.grfAccessPermissions = 0x001F01FF  # FILE_ALL_ACCESS
    ea.grfAccessMode = 2                  # SET_ACCESS
    ea.grfInheritance = 0                 # NO_INHERITANCE
    ea.Trustee.TrusteeForm = 0            # TRUSTEE_IS_SID
    ea.Trustee.TrusteeType = 1            # TRUSTEE_IS_USER
    ea.Trustee.ptstrName = ctypes.cast(sid_buf, ctypes.c_void_p)
    pacl = ctypes.c_void_p()
    rc = adv.SetEntriesInAclW(1, ctypes.byref(ea), None, ctypes.byref(pacl))
    if rc != 0 or not pacl.value:
        raise OSError(int(rc), f"SetEntriesInAclW 失败: {rc}")
    try:
        # 提升权限的 Windows 进程可能把 Administrators 组设为新文件所有者。
        # 显式设置当前用户为所有者，并保护仅含该用户的 DACL。
        # OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
        rc = adv.SetNamedSecurityInfoW(str(p.resolve()), 1, 0x80000005,
                                       ctypes.cast(sid_buf, ctypes.c_void_p), None, pacl, None)
        if rc != 0:
            raise OSError(int(rc), f"SetNamedSecurityInfoW 失败: {rc}")
    finally:
        k32.LocalFree(pacl)
    report = discovery_file_acl_report(p)
    if not report["ok"]:
        raise PermissionError(f"发现文件 ACL 校验未通过: {report['differences']}")


def discovery_file_acl_report(path: str | Path) -> dict:
    """返回发现文件实际 ACL 与预期最小权限的可读差异（不含文件内容/令牌）。"""
    p = Path(path)
    report = {
        "path": str(p), "exists": p.exists(), "ok": False,
        "owner_sid": None, "dacl_protected": False, "ace_count": 0, "aces": [],
        "current_user_sid": None, "posix_mode": None,
        "expected": {"owner": "current_user", "ace_count": 1, "ace_type": "ALLOW",
                     "ace_flags": 0, "mask": "0x001f01ff"},
        "differences": [], "error": None,
    }
    if not p.exists():
        report["differences"].append("发现文件不存在")
        return report
    if os.name != "nt":
        try:
            mode = stat.S_IMODE(p.stat().st_mode) & 0o777
            report["posix_mode"] = oct(mode)
            report["ok"] = mode == 0o600
            if not report["ok"]:
                report["differences"].append(f"POSIX mode 预期 0o600，实际 {oct(mode)}")
        except OSError as exc:
            report["error"] = str(exc)
        return report

    sid = _win_current_user_sid()
    if not sid:
        report["error"] = "无法获取当前用户 SID"
        report["differences"].append("无法确定当前用户 SID")
        return report

    try:
        import ctypes
        from ctypes import wintypes

        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        adv.GetNamedSecurityInfoW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_int, wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p)]
        adv.GetNamedSecurityInfoW.restype = wintypes.DWORD
        adv.GetAclInformation.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                          wintypes.DWORD, ctypes.c_int]
        adv.GetAclInformation.restype = wintypes.BOOL
        adv.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD,
                               ctypes.POINTER(ctypes.c_void_p)]
        adv.GetAce.restype = wintypes.BOOL
        adv.GetSecurityDescriptorControl.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD)]
        adv.GetSecurityDescriptorControl.restype = wintypes.BOOL
        adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
        adv.ConvertSidToStringSidW.restype = wintypes.BOOL
        k32.LocalFree.argtypes = [ctypes.c_void_p]
        k32.LocalFree.restype = ctypes.c_void_p

        def sid_text(psid) -> Optional[str]:
            if not psid:
                return None
            buf = ctypes.c_wchar_p()
            if not adv.ConvertSidToStringSidW(psid, ctypes.byref(buf)):
                return None
            try:
                return str(buf.value)
            finally:
                k32.LocalFree(ctypes.cast(buf, ctypes.c_void_p))

        class _AclSizeInfo(ctypes.Structure):
            _fields_ = [("AceCount", wintypes.DWORD), ("AclBytesInUse", wintypes.DWORD),
                        ("AclBytesFree", wintypes.DWORD)]

        class _AceHeader(ctypes.Structure):
            _fields_ = [("AceType", wintypes.BYTE), ("AceFlags", wintypes.BYTE),
                        ("AceSize", wintypes.WORD)]

        user_str = sid_text(ctypes.cast(ctypes.c_char_p(sid), ctypes.c_void_p))
        report["current_user_sid"] = user_str
        p_owner = ctypes.c_void_p()
        p_dacl = ctypes.c_void_p()
        p_sec = ctypes.c_void_p()
        # GetNamedSecurityInfoW 共 8 参：name, type, info, owner, group, dacl, sacl, sec_desc
        rc = adv.GetNamedSecurityInfoW(str(p.resolve()), 1, 5,
                                       ctypes.byref(p_owner), None,
                                       ctypes.byref(p_dacl), None, ctypes.byref(p_sec))
        if rc != 0:
            report["error"] = f"GetNamedSecurityInfoW rc={rc}"
            report["differences"].append(report["error"])
            return report
        try:
            report["owner_sid"] = sid_text(p_owner)
            control = wintypes.DWORD()
            revision = wintypes.DWORD()
            if adv.GetSecurityDescriptorControl(p_sec, ctypes.byref(control), ctypes.byref(revision)):
                report["dacl_protected"] = bool(control.value & 0x1000)
            info = _AclSizeInfo()
            if p_dacl.value and adv.GetAclInformation(p_dacl, ctypes.byref(info),
                                                      ctypes.sizeof(info), 2):
                report["ace_count"] = int(info.AceCount)
                for idx in range(int(info.AceCount)):
                    p_ace = ctypes.c_void_p()
                    if not adv.GetAce(p_dacl, idx, ctypes.byref(p_ace)):
                        report["aces"].append({"index": idx, "error": "GetAce 失败"})
                        continue
                    hdr = ctypes.cast(p_ace, ctypes.POINTER(_AceHeader)).contents
                    base = ctypes.addressof(hdr.contents) if hasattr(hdr, "contents") else p_ace.value
                    mask = wintypes.DWORD.from_address(base + 4).value
                    sid_str = sid_text(ctypes.c_void_p(base + 8))
                    report["aces"].append({
                        "index": idx, "type": int(hdr.AceType),
                        "type_name": "ALLOW" if hdr.AceType == 0 else ("DENY" if hdr.AceType == 1 else str(hdr.AceType)),
                        "flags": int(hdr.AceFlags), "mask": f"0x{mask:08x}", "sid": sid_str,
                    })
        finally:
            k32.LocalFree(p_sec)

        diffs = report["differences"]
        if report["owner_sid"] != user_str:
            diffs.append(f"所有者预期当前用户 {user_str}，实际 {report['owner_sid']}")
        if report["ace_count"] != 1:
            diffs.append(f"ACE 数量预期 1，实际 {report['ace_count']}")
        for ace in report["aces"]:
            if ace.get("error"):
                diffs.append(ace["error"])
                continue
            if ace["type"] != 0:
                diffs.append(f"ACE[{ace['index']}] 类型预期 ALLOW(0)，实际 {ace['type']}")
            if ace["sid"] != user_str:
                diffs.append(f"ACE[{ace['index']}] 主体预期 {user_str}，实际 {ace['sid']}")
            if ace["mask"] != "0x001f01ff":
                diffs.append(f"ACE[{ace['index']}] 权限预期 0x001f01ff，实际 {ace['mask']}")
            if ace["flags"] != 0:
                diffs.append(f"ACE[{ace['index']}] 继承标志预期 0，实际 {ace['flags']}")
        report["ok"] = not diffs
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["differences"].append(report["error"])
    return report


def discovery_file_acl_ok(path: str | Path) -> bool:
    """核查发现文件是否仅当前用户可访问；无法判定时保守返回 False。"""
    return bool(discovery_file_acl_report(path)["ok"])
