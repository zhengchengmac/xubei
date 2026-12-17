# -*- coding: utf-8 -*-
"""平台插件注册表：自动发现 xubei/providers/*.py，集中管理签到、盘查与台账元数据。

新增一个 AI 平台只需在 xubei/providers/ 下新建一个模块并调用 register_provider(...)：
- 自动进入 main() 的领取阶段与盘查阶段
- 自动注册到 BALANCE_REFRESH（支持 --balance <key> 与 --balance-all）
- 自动接入 LEDGER_NAMES、多账号台账归属、凭据健康检查与 Magpie 最近模型映射
"""
from dataclasses import dataclass
import importlib
import pkgutil
from typing import Callable, Optional


@dataclass(frozen=True)
class ProviderSpec:
    key: str                                      # 盘查与 --balance 的主键（如 "qoder", "trae", "codebuddy"）
    name: str                                     # 菜单/报错展示名（如 "Trae CN", "豆包工作"）
    inventory: Callable[[], None]                 # 只读盘查函数：往 core.INVENTORY 写入本家行
    collect: Optional[Callable[[], dict]] = None  # 每日领取/签到函数（可选）；返回 {name, state, detail}
    collect_name: str = ""                        # 领取异常时写入 items 的 name（默认同 name）
    family: str = ""                              # human_error(e, family) 的家族名（默认同 ledger_name 或 name）
    ledger_name: str = ""                         # 台账里的 service 名（空表示该家不记积分台账）
    multi_account: bool = False                   # 是否支持 <key>-<acct> 多账号拆行与分账号台账
    key_prefix_match: bool = False                # 如 qoder-<uid8> 这类前缀匹配（按 uid8 归属台账）
    balance_order: int = 100                      # BALANCE_REFRESH / --balance-all 中的排序权重
    collect_order: int = 100                      # main() 领取阶段的执行顺序
    inventory_order: int = 100                    # main() 只读盘查阶段的执行顺序
    inventory_phase: str = "main"                 # "main"（重试前）或 "post_retry"（重试后，如 doubao/opencode）
    run_inventory_in_main: bool = True            # main() 里是否单独调 inventory（已在 collect 里读过的可设 False）
    skip_inventory_if_present: bool = False       # 若本轮 INVENTORY 已有该 key 则跳过重复盘查
    retry_on_fail: bool = False                   # 纯只读盘查首次失败时，是否在 main() 末尾等待 1 秒重试一次
    post_inventory: Optional[Callable[[], None]] = None       # 盘查后的钩子（如 zcode_night_card）
    credentials_check: Optional[Callable[[], list]] = None    # 凭据到期健康检查钩子（如 qoder）
    collect_error_fallback: Optional[Callable[[str], None]] = None  # collect 抛未捕获异常时的兜底盘查行
    no_expiry_note: str = ""                      # 无未过期领取记录时的默认 expires 文案（如 qoder/minimax）
    magpie_affinity: tuple = ()                   # 关联的 Magpie affinity provider 名（自动补“最近模型”）


_REGISTRY: dict[str, ProviderSpec] = {}
_DISCOVERED = False
_BALANCE_REFRESH_VIEW: dict[str, Callable[[], None]] = {}
_LEDGER_NAMES_VIEW: dict[str, str] = {}


def _sync_views():
    ordered = sorted(_REGISTRY.values(), key=lambda s: (s.balance_order, s.key))
    _BALANCE_REFRESH_VIEW.clear()
    _LEDGER_NAMES_VIEW.clear()
    for spec in ordered:
        _BALANCE_REFRESH_VIEW[spec.key] = spec.inventory
        if spec.ledger_name:
            _LEDGER_NAMES_VIEW[spec.key] = spec.ledger_name


def register_provider(spec: ProviderSpec) -> ProviderSpec:
    """注册（或覆盖）一个平台 provider，并同步刷新对外视图与 Magpie affinity 映射。"""
    _REGISTRY[spec.key] = spec
    _sync_views()
    if spec.magpie_affinity:
        from . import magpie
        for prov in spec.magpie_affinity:
            existing = magpie.MAGPIE_PROVIDER_ROWS.get(prov, ())
            if spec.key not in existing:
                magpie.MAGPIE_PROVIDER_ROWS[prov] = tuple(existing) + (spec.key,)
    return spec


def unregister_provider(key: str) -> None:
    """注销一个平台 provider（主要供单元测试清理临时 mock provider 使用）。"""
    if key in _REGISTRY:
        _REGISTRY.pop(key, None)
        _sync_views()


def discover_providers() -> list[ProviderSpec]:
    """自动扫描并导入 xubei/providers/ 下全部插件模块（幂等）。"""
    global _DISCOVERED
    if not _DISCOVERED:
        from . import providers as providers_pkg
        for mod_info in sorted(pkgutil.iter_modules(providers_pkg.__path__), key=lambda m: m.name):
            if mod_info.name.startswith("_"):
                continue
            importlib.import_module(f"{providers_pkg.__name__}.{mod_info.name}")
        _DISCOVERED = True
    return get_providers()


def get_providers() -> list[ProviderSpec]:
    return sorted(_REGISTRY.values(), key=lambda s: (s.balance_order, s.key))


def get_provider(key: str) -> Optional[ProviderSpec]:
    return _REGISTRY.get(key)


def get_collect_providers() -> list[ProviderSpec]:
    return sorted(
        (s for s in _REGISTRY.values() if s.collect is not None),
        key=lambda s: (s.collect_order, s.key),
    )


def get_inventory_providers(phase: str = "main") -> list[ProviderSpec]:
    return sorted(
        (s for s in _REGISTRY.values() if s.run_inventory_in_main and s.inventory_phase == phase),
        key=lambda s: (s.inventory_order, s.key),
    )


def get_balance_refresh_map() -> dict[str, Callable[[], None]]:
    """返回与注册表实时同步的 {key: inventory_fn} 映射。"""
    return _BALANCE_REFRESH_VIEW


def get_ledger_names() -> dict[str, str]:
    """返回与注册表实时同步的 {key: ledger_service_name} 映射。"""
    return _LEDGER_NAMES_VIEW


def get_multi_account_keys() -> set[str]:
    return {s.key for s in _REGISTRY.values() if s.multi_account}


def get_multi_account_services() -> set[str]:
    return {s.ledger_name for s in _REGISTRY.values() if s.multi_account and s.ledger_name}
