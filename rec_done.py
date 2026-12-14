import subprocess, sys
msg = ("灵枢 v6.35.5 完成（2026-12-14，已推 8ba1614）：①教训自动抽取 scripts/lesson_extract.py"
       "（symptoms/classify 9类/tags/enrich，纯函数），add_lesson 自动写三字段且老条目兼容；"
       "②prior 纳入 symptoms/tags/category 匹配——实测用**字面不一致**的报错文本 'connection timed out' "
       "能命中写着 ERR_CONNECTION_TIMED_OUT 的教训，这是本功能全部意义；"
       "③shape_audit.trend() 用 created 切分做 64 格跨时间对比。**重要诚实结论**：本库趋势暂不可用"
       "（407条里30天内406条，切分后'之前'仅14条，首版'某格暴涨28pp'是分母太小的假象）→ "
       "加可靠性闸 total_before<20 标 reliable=false 不出告警，报告直说'暂时看不出趋势'。"
       "**第三次 .git 损坏（缺 HEAD/config/index）**：已修复并查明 root cause 线索——"
       "存在 prunable worktree (ls-ci-sim 指向已删除的临时目录)，已 git worktree prune 清掉；"
       "但**未确证**就是它导致，需持续观察是否复发。修复时还需补 config 里的 remote token 与 user 身份。"
       "**教训：.git 三件套(HEAD/config/index)反复丢失时，先 git worktree list 看有没有 prunable 残留**。")
r = subprocess.run([sys.executable, "scripts/brain.py", "lesson", msg],
                   capture_output=True, text=True, encoding="utf-8", errors="replace")
print((r.stdout or "").strip()[-300:])
