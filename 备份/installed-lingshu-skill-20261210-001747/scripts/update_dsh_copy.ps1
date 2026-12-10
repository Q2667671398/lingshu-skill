# 灵枢 → DSH 插件目录热同步（按发布清单精确复制，不重启 DSH）
#
# 用法（从哪个目录跑都行，脚本自己定位仓库根）：
#   powershell -ExecutionPolicy Bypass -File "<仓库>\scripts\update_dsh_copy.ps1"
#   powershell -ExecutionPolicy Bypass -File "<仓库>\scripts\update_dsh_copy.ps1" -Profile desktop
#
# 为什么不再用 robocopy /E 整目录复制：那会把仓库旁边的本地杂物一起塞进插件目录
# （实测 .tmp_refs 129 MB、_ui_probe 12 MB、panel_src/tests 若干），而 DSH 只需要
# 发布清单 manifest.json 里的交付物。现在只拷清单里列出的文件（当前 65 个）。
#
# P1-1：engine/ 是 scripts/+docs/ 的派生副本，已从 git 移除（见 .gitignore）。
# 它不在发布清单里，本脚本也不复制它——目标副本的 engine 由市场包安装时带进来。
# 若从全新 clone 跑本脚本，磁盘可能还没有 engine；此时先手动跑一次
# `python scripts\sync_engine.py` 生成（幂等），否则同步后 doctor 的 engine-sync
# 会因源端缺 engine 而红。生成 engine 属于发版/打包职责，不塞进本脚本以免引入
# "找不到 python 解释器"的新失败点。
# 退出码：0 成功；1 有文件没拷成（多半是 DSH 正占用，完全退出 DSH 后重跑）。

param(
    [string]$Profile = ""
)

$ErrorActionPreference = "Stop"

$src = Split-Path -Parent $PSScriptRoot          # 仓库根目录（本脚本在 scripts/ 下）
$profilesRoot = Join-Path $env:USERPROFILE ".dsh\profiles"

function Get-CopyVersion($dir) {
    # LS-139（v5.70）：坏 package.json 必须失败而非返回 "?"！
    # 旧实现 catch 一切返回 "?"——解析错误被当成"没版本"，脚本继续跑、最终报成功，
    # 但副本里的 package.json 已经损坏，DSH 加载必崩。
    try {
        $pkg = Get-Content -LiteralPath (Join-Path $dir "package.json") -Raw -Encoding UTF8 | ConvertFrom-Json
        $v = [string]$pkg.version
        if (-not $v) { throw "package.json 无 version 字段" }
        return $v
    } catch {
        if (-not (Test-Path -LiteralPath (Join-Path $dir "package.json"))) {
            return ""
        }
        throw "目标副本 package.json 解析失败（副本已损坏，拒绝在其上继续操作）：$($_.Exception.Message)"
    }
}

# 1) 找目标副本：指定 profile，否则自动挑所有已装 lingshu-skill 的 profile
$targets = @()
if ($Profile) {
    $one = Join-Path $profilesRoot "$Profile\node_modules\lingshu-skill"
    if (-not (Test-Path $one)) {
        Write-Host "[错误] profile「$Profile」下没有 lingshu-skill：$one" -ForegroundColor Red
        exit 1
    }
    $targets = @($one)
} elseif (Test-Path $profilesRoot) {
    foreach ($p in Get-ChildItem -LiteralPath $profilesRoot -Directory) {
        $d = Join-Path $p.FullName "node_modules\lingshu-skill"
        if (Test-Path $d) { $targets += $d }
    }
}
if (-not $targets) {
    Write-Host "[错误] 找不到任何 DSH profile 里的 lingshu-skill 副本。" -ForegroundColor Red
    Write-Host "       先让 DSH 装一次 lingshu-skill，或用 -Profile <名字> 指定 profile。" -ForegroundColor Red
    exit 1
}

# 2) 读发布清单
$mfPath = Join-Path $src "manifest.json"
if (-not (Test-Path $mfPath)) {
    Write-Host "[错误] 缺少 manifest.json（发布清单）：$mfPath" -ForegroundColor Red
    Write-Host "       先在仓库根运行：python scripts\make_manifest.py" -ForegroundColor Red
    exit 1
}
$manifest = Get-Content -LiteralPath $mfPath -Raw -Encoding UTF8 | ConvertFrom-Json
$files = @($manifest.files.PSObject.Properties | ForEach-Object { $_.Name })
if ($files.Count -eq 0) {
    Write-Host "[错误] manifest.json 里没有任何文件条目。" -ForegroundColor Red
    exit 1
}

# 3) 逐文件复制（不删除目标里多出来的旧文件，避免误删用户自装的东西）
# LS-140（v5.70）：PowerShell 热同步具备事务与回滚！
# 旧实现直接 Copy-Item 覆盖——中途失败留下"一半新一半旧"的混合副本。
# 现在：先整目录备份，失败时整体回滚，绝不留混合树。
$hadFailure = $false
foreach ($dst in $targets) {
    $before = Get-CopyVersion $dst
    if (-not $before) {
        Write-Host ("[跳过] {0}：副本尚未安装（package.json 不存在）" -f $dst) -ForegroundColor Yellow
        continue
    }
    $copied = 0
    $failed = @()
    # —— 备份目标（事务回滚的退路）——
    $backup = "$dst.bak-$(Get-Date -Format yyyyMMddHHmmss)"
    try {
        Copy-Item -LiteralPath $dst -Destination $backup -Recurse -Force
    } catch {
        Write-Host ("[错误] 无法备份目标副本 {0}，拒绝在其上继续复制：{1}" -f $dst, $_.Exception.Message) -ForegroundColor Red
        exit 1
    }
    $allOk = $true
    foreach ($rel in $files) {
        $relWin = $rel -replace '/', '\'
        $s = Join-Path $src $relWin
        $d = Join-Path $dst $relWin
        try {
            if (-not (Test-Path -LiteralPath $s)) { throw "源文件缺失" }
            $dDir = Split-Path -Parent $d
            if (-not (Test-Path -LiteralPath $dDir)) {
                New-Item -ItemType Directory -Force -Path $dDir | Out-Null
            }
            Copy-Item -LiteralPath $s -Destination $d -Force
            $copied++
        } catch {
            $failed += ("{0} —— {1}" -f $rel, $_.Exception.Message)
            $allOk = $false
        }
    }
    if (-not $allOk) {
        # LS-140：回滚——删除部分更新的副本，从备份恢复原状
        Write-Host ("[回滚] {0}：复制失败，恢复备份状态" -f $dst) -ForegroundColor Yellow
        try {
            Remove-Item -LiteralPath $dst -Recurse -Force
            Rename-Item -LiteralPath $backup -NewName (Split-Path -Leaf $dst)
        } catch {
            Write-Host ("[严重] 回滚失败！副本 {0} 处于混合状态，请手动从备份 {1} 恢复" -f $dst, $backup) -ForegroundColor Red
        }
        $hadFailure = $true
        Write-Host ("       失败 {0} 个（多半是 DSH 正在占用文件，完全退出 DSH 后重跑）：" -f $failed.Count) -ForegroundColor Yellow
        $failed | Select-Object -First 5 | ForEach-Object { Write-Host ("         - {0}" -f $_) -ForegroundColor Yellow }
        continue
    }
    # 成功：清理备份
    try { Remove-Item -LiteralPath $backup -Recurse -Force } catch {}
    $after = Get-CopyVersion $dst
    Write-Host ("[同步] {0}" -f $dst)
    Write-Host ("       版本 {0} -> {1}，复制 {2}/{3} 个文件" -f $before, $after, $copied, $files.Count) -ForegroundColor Green
}

if ($hadFailure) { exit 1 }

Write-Host "[完成] 把 lingshu-skill 插件关一次再开一次（或重启 DSH），新版本才会被加载。" -ForegroundColor Green
Write-Host "       验证（B2：别只看复制成功）：python scripts\brain.py doctor" -ForegroundColor Green
Write-Host "         - plugin-loaded PASS = 副本与源码一致，且之后有过「会话开始」记录" -ForegroundColor Green
Write-Host "         - 若 WARN『副本比最近一次会话开始新』= 还没重载，重启 APP 再验" -ForegroundColor Green
Write-Host "         - release-drift 只比版本号，不能证明已加载" -ForegroundColor Green
