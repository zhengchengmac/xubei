# -*- coding: utf-8 -*-
"""各平台 provider 插件目录。

xubei.registry.discover_providers() 会自动导入本目录下所有非下划线开头的模块；
每个模块在导入时调用 register_provider(ProviderSpec(...)) 完成自注册。
"""
