"""Rivulet V3 always-on 领域内核（V3.1+）。

依赖方向：contracts 无业务依赖；store 依赖 Journal；领域服务依赖 store 与窄接口；
适配器依赖领域服务；UI 仅依赖 IPC DTO。所有 SQLite 写入经 V3Store 同一事务协调器。
"""
