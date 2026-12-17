# -*- coding: utf-8 -*-
"""续杯核心包：将各 AI 编程工具的签到与额度盘查拆分为独立可插拔的 provider 模块。

新增平台只需在 xubei/providers/ 下新建一个 .py 文件并调用 register_provider(...)，
无需修改 领积分.py 或 xubei/runner.py。
"""
