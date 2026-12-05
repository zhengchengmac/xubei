#!/bin/bash
# 把 Qoder 桌面端「当前登录的那个账号」导进本工具的本地账号表。
# 做什么：读一次系统钥匙串口令 + 解桌面端自己的登录文件，把 uid/账号名/token 写进项目根的 .qoder-accounts.json（0600，不进 git）。
# 不做什么：不发签到、不改客户端配置、不上传任何东西。
# 第一次会弹系统授权窗（问你要不要允许读 Qoder 的钥匙串条目）——点「始终允许」，以后定时任务不再弹。
# 定时任务本身不读钥匙串，只读这份账号表；你在桌面端换了账号，再双击一次这个脚本就行。

cd "$(dirname "$0")" || exit 1
./.venv/bin/python 领积分.py --import-qoder
rc=$?
if [ $rc -ne 0 ]; then
  echo "导入失败，退出码 ${rc}（上面那行中文就是原因，可以直接转给 AI）"
fi
if [ -t 0 ]; then read -r -p "弄完按回车关闭这个窗口…"; fi
exit $rc
