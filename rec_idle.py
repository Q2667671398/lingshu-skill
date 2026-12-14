import io, json, subprocess, sys
msg = ("灵枢面板手机连不上根因确认（2026-12-14）：**panel_idle_minutes 空闲自杀**是主因——"
       "默认1分钟，手机打开那一刻服务往往已退出，浏览器报 ERR_CONNECTION_TIMED_OUT（超时而非拒绝，符合'进程不在'）。"
       "对照法定位：用户提示 jingtu-web 手机能连而灵枢不能——两者都绑 0.0.0.0、都无防火墙阻拦，"
       "差别是 jingtu 常驻、灵枢空闲自杀。已调成5分钟（用户要求：不能0=永不退，否则后台常驻占内存；"
       "5分钟兼顾手机访问与关窗回收）。**排查中还发现**：Windows防火墙有两条 Python 的 Block 规则（360/管家装的），"
       "Block 优先于 Allow → 之前建 8765 端口放行规则无效；已禁用并加程序级放行。"
       "360/腾讯管家当前进程未运行（仅注册残留），不是它们在拦。"
       "**教训：以后'手机连不上'先查服务是否还活着（netstat），再查防火墙——顺序反了会白查半天。**")
r = subprocess.run([sys.executable, "scripts/brain.py", "remember", msg,
                    "--kind", "episode", "--importance", "8"],
                   capture_output=True, text=True, encoding="utf-8", errors="replace")
print((r.stdout or "")[-200:])
if r.returncode:
    print("stderr:", (r.stderr or "")[-300:])
