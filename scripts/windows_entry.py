"""Windows distribution entry point and private DSH bridge."""
import sys


def _shutdown_idle_daemon(connector, client):
    """Only stop through the atomic idle protocol used by current daemons."""
    import time
    status = client.status()
    if status.get("idle_shutdown_protocol") != 1:
        raise RuntimeError("后台不支持安全空闲关闭，请先在旧版中结束任务并停止后台")
    result = client.shutdown_if_idle()
    if not result.get("accepted"):
        raise RuntimeError("后台仍有任务，已保留后台")
    deadline = time.monotonic() + connector.timeout_s
    while time.monotonic() < deadline:
        info = connector._read_info_raw()
        if not info or info.get("pid") != client.daemon_pid or info.get("token") != client.token:
            return
        time.sleep(0.05)
    raise RuntimeError("后台正在关闭，请稍后重试")


def main():
    args = sys.argv[1:]
    if args[:1] == ["--dsh-window-helper"]:
        from rivulet.vision.background_helper import main as window_helper_main
        return window_helper_main()
    if args[:1] == ["--dsh-orb"]:
        from rivulet.integrations.dsh_orb import main as orb_main
        return orb_main()
    if args[:1] == ["--dsh-tool"]:
        from rivulet.integrations.dsh_tool import main as tool_main
        return tool_main()
    if args[:1] == ["--dsh-worker"]:
        from rivulet.integrations.dsh_worker import main as worker_main
        return worker_main()
    if args[:1] == ["--version"]:
        from rivulet import __version__
        print(__version__)
        return 0
    if args[:1] == ["--dsh-prepare"]:
        import json
        from rivulet.desktop.daemon_bridge import DaemonConnector
        connector = DaemonConnector()
        try:
            existing = connector._client_from_info()
            if existing is not None:
                status = existing.status()
                terminal = {"done", "completed", "stopped", "cancelled", "canceled",
                            "error", "failed", "incomplete", "unverified", "max_steps"}
                if status.get("state") != "idle" or any(
                        t.get("status") not in terminal for t in existing.tasks()):
                    raise RuntimeError("Rivulet has an active task; retry after it finishes")
                _shutdown_idle_daemon(connector, existing)
            client = connector.connect()
            import hashlib, os
            owner = connector.workspace / "desktop" / "dsh_bridge_owner.json"
            owner.parent.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256(os.environ["RIVULET_API_KEY"].encode()).hexdigest()
            owner.write_text(json.dumps({"pid": client.daemon_pid, "digest": digest}), encoding="utf-8")
            print(json.dumps({"ready": True}), flush=True)
            return 0
        except Exception as exc:
            print(json.dumps({"error": str(exc)}), flush=True)
            return 1
    if args[:1] == ["--dsh-stop"]:
        import hashlib, json, os
        from rivulet.desktop.daemon_bridge import DaemonConnector
        connector = DaemonConnector()
        client = connector._client_from_info()
        owner = connector.workspace / "desktop" / "dsh_bridge_owner.json"
        try:
            record = json.loads(owner.read_text(encoding="utf-8"))
            digest = hashlib.sha256(os.environ["RIVULET_API_KEY"].encode()).hexdigest()
            if client is None or record.get("pid") != client.daemon_pid or record.get("digest") != digest:
                return 1
            if client.status().get("state") != "idle":
                return 2
            _shutdown_idle_daemon(connector, client)
            owner.unlink(missing_ok=True)
            return 0
        except (OSError, ValueError, KeyError, RuntimeError):
            pass
        return 1
    if args[:1] == ["--daemon-internal"]:
        from rivulet.stream.daemon_main import main as daemon_main
        return daemon_main(args[1:])
    if args[:1] == ["--dsh-submit"]:
        import json
        from rivulet.desktop.daemon_bridge import DaemonConnector
        try:
            goal = sys.stdin.read().strip()
            if not goal:
                raise ValueError("任务不能为空")
            client = DaemonConnector().connect()
            task_id = client.submit(goal, source="dsh")
            print(json.dumps({"task_id": task_id}, ensure_ascii=False), flush=True)
            return 0
        except Exception as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), flush=True)
            return 1
    if not args:
        args = ["desktop"]
    from rivulet.entry import main as cli_main
    return cli_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
