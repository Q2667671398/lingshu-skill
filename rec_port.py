import io, subprocess, sys

msg = (
    "灵枢面板【电脑端口 vs 手机端口】的混淆点（2026-12-14 用户问）："
    "面板只有一个服务、一个端口 8765，监听 0.0.0.0；不存在\"手机专用端口\"。"
    "电脑用 http://127.0.0.1:8765（回环，仅本机），手机必须用 http://192.168.2.73:8765（局域网IP）——"
    "手机上输 127.0.0.1 指的是手机自己，永远连不上电脑。"
    "同一端口两者待遇不同（这是设计不是bug）：电脑走回环→视为主人，直接注入32字符token、免配对；"
    "手机走局域网→视为外部设备→需6位配对码(panel_require_pair)，配对后该设备记住令牌。"
    "排查手机连不上的正确顺序：①先 netstat 查服务是否还活着（panel_idle_minutes 空闲自杀是头号原因）"
    "②再查防火墙（注意 Windows 里 Block 规则优先于 Allow，360/管家会装 Python 的 Block）"
    "③最后才怀疑路由器 AP 隔离。"
)
r = subprocess.run([sys.executable, "scripts/brain.py", "remember", msg,
                    "--kind", "fact", "--importance", "9",
                    "--tags", "面板,手机访问,端口,排查顺序,局域网"],
                   capture_output=True, text=True, encoding="utf-8", errors="replace")
print((r.stdout or "").strip()[-160:])
if r.returncode:
    print("stderr:", (r.stderr or "")[-300:])
