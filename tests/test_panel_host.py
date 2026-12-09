# -*- coding: utf-8 -*-
"""panel-host.js 行��验证：ping 探测 / 托管契约（LS3-216②）。"""
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
PH = ROOT / "cordis-plugin" / "panel-host.js"
CRON = ROOT / "cordis-plugin" / "lingshu-cron" / "plugin.js"


def test_source_contract():
    src = PH.read_text(encoding="utf-8")
    assert "'--no-browser'" in src, "托管拉起必须带 --no-browser（不弹浏览器，弹窗是桌面 launcher 的事）"
    assert "LINGSHU_PANEL_MANAGED" in src, "托管标记缺失"
    assert "'/api/ping'" in src, "健康检查必须走免鉴权的 /api/ping"
    assert "stdio: 'ignore'" in src, "子进程 stdio 必须丢弃（防管道积压）"
    assert "windowsHide: true" in src, "必须隐藏窗口"
    cron = CRON.read_text(encoding="utf-8")
    assert "ensurePanelService" in cron and "stopPanelService" in cron
    assert "process.once('exit'" in cron, "宿主退出钩子缺失"


def _run_node_probe():
    """node 实测：pingPanel 对死端口 false。（显式开关下才跑，避免 CI 卡网络）"""
    if os.environ.get("LINGSHU_TEST_NODE_PROBE") != "1":
        return
    script = (
        "import { pingPanel } from './cordis-plugin/panel-host.js';"
        "const dead = await pingPanel(59987);"
        "console.log('dead-port:', dead);"
        "if (dead) process.exit(1);"
    )
    r = subprocess.run(["node", "--input-type=module", "-e", script],
                       capture_output=True, text=True, timeout=15, cwd=str(ROOT))
    assert "dead-port: false" in r.stdout, (r.stdout, r.stderr)


def test_node_probe():
    _run_node_probe()


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"FAIL {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"ERROR {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
