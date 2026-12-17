#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""续杯命令行入口与向后兼容门面。

所有平台实现已模块化拆分至 xubei/ 包：
- xubei/core.py        核心基础设施（锁、原子写、HTTP、日志、台账落盘与压缩）
- xubei/magpie.py      Magpie 只读集成（额度短缓存、plugin-auth、最近模型）
- xubei/registry.py    平台插件注册表与自动发现
- xubei/providers/*.py 各 AI 平台独立插件（新增平台只需在此目录加一个文件）
- xubei/campaigns.py   活动页与免费模型活动监控
- xubei/runner.py      由注册表驱动的主调度器与 CLI

本文件保持薄入口：
1. 直接运行（launchd / Swift 菜单栏 / 导入脚本）调用 xubei.runner.cli()；
2. 作为模块导入（如 tests/test_领积分.py）时通过 _FacadeModule 透明转发所有读写与 monkeypatch。
"""
import subprocess
import sys
import time
import types

from xubei import campaigns, core, magpie, registry, runner


def _build_symbol_owners():
    """建立符号名 -> 所属子模块的映射，供门面透明转发属性读写与测试 monkeypatch。"""
    registry.discover_providers()
    owners = {}
    modules = [core, magpie, campaigns, runner, registry]
    for name, mod in sorted(sys.modules.items()):
        if name.startswith("xubei.providers.") and mod is not None:
            modules.append(mod)
    for mod in modules:
        mod_name = mod.__name__
        for attr, val in vars(mod).items():
            if attr.startswith("__") and attr.endswith("__"):
                continue
            if isinstance(val, types.ModuleType):
                continue
            val_mod = getattr(val, "__module__", None)
            if val_mod and val_mod.startswith("xubei.") and val_mod != mod_name:
                continue
            owners.setdefault(attr, mod)
    return owners


class _FacadeModule(types.ModuleType):
    """向后兼容门面：读取/修改/monkeypatch 原单文件符号时直接同步到对应子模块。"""

    def __getattribute__(self, name):
        if name != "_symbol_owners" and not (name.startswith("__") and name.endswith("__")):
            try:
                owners = object.__getattribute__(self, "_symbol_owners")
            except AttributeError:
                owners = None
            if owners and name in owners:
                return getattr(owners[name], name)
        return object.__getattribute__(self, name)

    def __setattr__(self, name, value):
        try:
            owners = object.__getattribute__(self, "_symbol_owners")
        except AttributeError:
            super().__setattr__(name, value)
            return
        owner = owners.get(name)
        if owner is not None:
            setattr(owner, name, value)
        super().__setattr__(name, value)

    def __delattr__(self, name):
        try:
            owners = object.__getattribute__(self, "_symbol_owners")
        except AttributeError:
            super().__delattr__(name)
            return
        owner = owners.get(name)
        if owner is not None and hasattr(owner, name):
            delattr(owner, name)
        if name in object.__getattribute__(self, "__dict__"):
            super().__delattr__(name)

    def __dir__(self):
        owners = object.__getattribute__(self, "_symbol_owners")
        return sorted(set(super().__dir__()) | set(owners.keys()))


if __name__ != "__main__":
    _facade = _FacadeModule(__name__, __doc__)
    for _k in ("__file__", "__package__", "__loader__", "__spec__", "__cached__"):
        if _k in globals():
            object.__setattr__(_facade, _k, globals()[_k])
    object.__setattr__(_facade, "time", time)
    object.__setattr__(_facade, "subprocess", subprocess)
    _owners = _build_symbol_owners()
    # 同步写入 __dict__：让 pytest monkeypatch 检查 __dict__ 时能看到原值，teardown 正确还原
    for _sym, _owner in _owners.items():
        object.__setattr__(_facade, _sym, getattr(_owner, _sym))
    object.__setattr__(_facade, "_symbol_owners", _owners)
    sys.modules[__name__] = _facade


if __name__ == "__main__":
    if "--balance-all" in sys.argv:
        sys.exit(runner.cli(sys.argv))
    sys.exit(runner.cli(sys.argv))
