import subprocess, sys
msg = ("灵枢 v6.40.1 发现并修复（2026-12-15）：**context-pressure 会话 id 截断 bug**——"
       "cordis-plugin/lingshu-startup/context-pressure.js 用 "
       "String(session.id).slice(-40) 从**尾部**截 40 位；会话 id 一超过 40 字符，"
       "前缀 'sess' 被砍掉只剩 'ion-<uuid>'，于是文件名变成 "
       ".context-pressure-ion-3953d6f7-….json。实测记忆库堆了 8 个这种残片"
       "（9 个 .context-pressure* 里 8 个是残片），每轮还新增一个，"
       "把备份的永久文件数一路撑大。已修为「可读前缀 16 位 + 稳定 FNV-1a 短哈希」"
       "（同一 id 恒定映射同一文件名，不再产生新碎片），并清掉 8 个历史残片进垃圾桶。"
       "**教训：文件名里的 id 截断要截头部不能截尾部**——尾部常是无意义 uuid，"
       "截掉头部会留下看似有意义实则误导的残名。"
       "**遗留未解**：brain.py backup 的 testzip 完整性校验仍失败（坏包 0.0MB，"
       "但同样的 665 个文件用脚本直连打包 testzip 全过；昨天 15:12 的备份 649 条目也全过）。"
       "已排除：磁盘空间充足、vault magic 不混淆、pwd 赋值无害、非并发写入。未定位，需下轮继续。")
r = subprocess.run([sys.executable, r"scripts\brain.py", "remember", msg,
                    "--kind", "episode", "--importance", "8"],
                   capture_output=True, text=True, encoding="utf-8", errors="replace")
print((r.stdout or "").strip()[-140:])
