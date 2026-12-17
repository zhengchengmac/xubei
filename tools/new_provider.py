#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""续杯新平台插件脚手架：一键生成 xubei/providers/<key>.py 与 tests/test_<key>.py 标准骨架。"""
import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")


def _render_provider(
    key: str,
    name: str,
    service: str,
    unit: str,
    magpie_provider: str,
    readonly: bool,
    multi_account: bool,
) -> str:
    collect_block = ""
    if not readonly:
        collect_block = f'''

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁止 3xx 自动跳转，防止 Cookie / Authorization 跨站泄露。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _beijing_today() -> str:
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")


def collect_{key}() -> dict:
    """每日签到：先查后签、只读 Magpie 凭据（绝不刷新令牌）、finally 清 Magpie 缓存。"""
    accounts = magpie.magpie_auth_all("{magpie_provider}")
    if not accounts:
        return {{"name": "{name}", "state": "skip", "detail": "未在 Magpie 检测到 {name} 登录态"}}

    # TODO: 按本机 Magpie 插件协议实现先查后签逻辑
    # - 已签：return {{"name": "{name}", "state": "already", "detail": "..."}}
    # - 刚签：try POST -> finally: magpie.invalidate_magpie_cache()
    # - 台账 grant_id 统一使用 _beijing_today()，多账号附带账号标识防互顶
    return {{"name": "{name}", "state": "skip", "detail": "TODO: 待实现 {name} 签到逻辑"}}
'''

    collect_arg = "None" if readonly else f"collect_{key}"
    ledger_arg = f'"{service}"' if service else '""'
    imports = "from datetime import datetime, timedelta, timezone\nimport urllib.request\n\n" if not readonly else ""

    return f'''# -*- coding: utf-8 -*-
"""{name} 平台插件：只读 Magpie 凭据{"（仅额度盘查）" if readonly else "、每日签到与额度盘查"}。"""
{imports}from .. import core, magpie, registry


def inventory_{key}() -> None:
    """只读额度盘查：对齐 Magpie /v1/magpie/quotas 口径写入 core.INVENTORY。"""
    # TODO: 读取 Magpie 卡片数据并调用 core.inventory_add(...)
    # 注意：若单个子包跨零点刚过期但总余额仍 > 0，expires_days 必须 clamp >= 0（或留 None），
    # 避免 Swift 侧 appIsDead 把有余额的账号误折叠进失效区。
    cards = magpie.magpie_quota_cards("{magpie_provider}")
    if not cards:
        core.inventory_add(
            "{key}",
            "{name}",
            None,
            unit="{unit}",
            note="Magpie 暂无 {name} 额度数据",
        )
        return
    for idx, card in enumerate(cards):
        row_key = f"{key}-{{idx + 1}}" if {str(multi_account)} and len(cards) > 1 else "{key}"
        core.inventory_add(
            row_key,
            "{name}",
            None,
            unit="{unit}",
            remaining=card.get("remaining"),
            total=card.get("total"),
            used=card.get("used"),
        )
{collect_block}

registry.register_provider(
    registry.ProviderSpec(
        key="{key}",
        name="{name}",
        inventory=inventory_{key},
        collect={collect_arg},
        ledger_name={ledger_arg},
        multi_account={str(multi_account)},
        balance_order=200,
        collect_order=200,
        inventory_order=200,
        magpie_affinity=("{magpie_provider}",),
    )
)
'''


def _render_test(key: str, name: str, readonly: bool) -> str:
    collect_test = ""
    if not readonly:
        collect_test = f'''

def test_collect_{key}_skips_without_auth(monkeypatch):
    monkeypatch.setattr(prov.magpie, "magpie_auth_all", lambda *_a, **_kw: [])
    res = prov.collect_{key}()
    assert res["name"] == "{name}"
    assert res["state"] == "skip"
'''

    return f'''# -*- coding: utf-8 -*-
"""{name} 插件单元测试。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xubei import core, registry
from xubei.providers import {key} as prov


def test_{key}_registered():
    registry.discover_providers()
    spec = registry.get_provider("{key}")
    assert spec is not None
    assert spec.name == "{name}"


def test_inventory_{key}_handles_empty_cards(monkeypatch):
    monkeypatch.setattr(core, "INVENTORY", [])
    monkeypatch.setattr(prov.magpie, "magpie_quota_cards", lambda *_a, **_kw: [])
    prov.inventory_{key}()
    assert len(core.INVENTORY) == 1
    assert core.INVENTORY[0]["key"] == "{key}"
{collect_test}'''


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="为续杯生成新平台插件与单元测试骨架")
    parser.add_argument("key", help="插件键名（小写字母开头，如 dumate）")
    parser.add_argument("name", help="菜单栏展示名（如 百度搭子）")
    parser.add_argument("--service", default="", help="台账 service 名（默认同 key 首字母大写；传空字符串禁用台账）")
    parser.add_argument("--unit", default="分", help="额度单位（默认：分）")
    parser.add_argument("--magpie-provider", default="", help="Magpie provider ID（默认同 key）")
    parser.add_argument("--readonly", action="store_true", help="仅只读盘查，不生成签到逻辑")
    parser.add_argument("--multi-account", action="store_true", help="支持多账号拆行与分账号台账")
    args = parser.parse_args(argv)

    key = args.key.strip().lower()
    if not KEY_RE.fullmatch(key):
        print(f"错误：key 不合法（需匹配 {KEY_RE.pattern}）：{args.key}", file=sys.stderr)
        return 2

    prov_path = ROOT / "xubei" / "providers" / f"{key}.py"
    test_path = ROOT / "tests" / f"test_{key}.py"
    for p in (prov_path, test_path):
        if p.exists():
            print(f"错误：目标文件已存在，拒绝覆盖：{p}", file=sys.stderr)
            return 1

    service = args.service if args.service else ("" if args.readonly else key.capitalize())
    magpie_prov = args.magpie_provider.strip() or key

    prov_path.write_text(
        _render_provider(key, args.name, service, args.unit, magpie_prov, args.readonly, args.multi_account),
        encoding="utf-8",
    )
    test_path.write_text(_render_test(key, args.name, args.readonly), encoding="utf-8")

    print(f"已生成插件骨架：{prov_path}")
    print(f"已生成单测骨架：{test_path}")
    print("后续接入清单：")
    print(f"  1. 放入官方图标：图标资源/{key}.png")
    print(f"  2. 在 Sources/main.swift 补齐 {key} 的显示名、座次、家族分组与今日实领映射")
    print(f"  3. 更新 tests/test_registry.py 与 tools/冒烟检查.sh，再跑 just check && just pytest")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
