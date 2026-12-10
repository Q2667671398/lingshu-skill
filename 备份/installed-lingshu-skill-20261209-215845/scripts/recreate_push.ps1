# 同名重建后的一次性推送脚本（灵枢）
#
# 背景：仓库历史里曾有两个提交署了 lingshu@users.noreply.github.com，GitHub 把它们
# 算成了一位真实用户（Kun (Emma) Chen）。现行 main 已经不含她任何提交，但 GitHub 侧
# 还留着旧对象与贡献者统计缓存。同名重建 + 只推干净历史，是唯一能立刻根治的办法。
#
# 本脚本只做三件事，且每步都先校验：
#   1. 校验：工作区干净、HEAD 是预期版本、每个 tag 剥开后都在 main 链上；
#   2. 推送：main + 逐个 tag（每个 tag 单独推，可以看清是哪个失败）；
#   3. 复核：远端 main == 本地 HEAD、远端 tag 数量 == 白名单数量。
#
# 用法（默认干跑，不推任何东西）：
#   powershell -ExecutionPolicy Bypass -File scripts\recreate_push.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\recreate_push.ps1 -Run
#   可选 -SkipTags 只推 main（不重建任何 Release）
#   可选 -Remote gitee|origin（默认 origin）

param(
    [switch]$Run,
    [switch]$SkipTags,
    [string]$Remote = "origin"
)

# 注意用 Continue：git 的 push 正常输出走 stderr（"To https://..."），
# 在 PowerShell 5.1 里配合 Stop 会把正常输出当成终止错误直接中断脚本。
$ErrorActionPreference = "Continue"
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo

# GitHub 直连在本机需要这组参数（实测：默认 0/3，HTTP/1.1+OpenSSL 3/3）
$tls = @("-c", "http.version=HTTP/1.1", "-c", "http.sslBackend=openssl")

Write-Host "== 1. 本地预检 ==" -ForegroundColor Cyan
# 只看已跟踪文件的改动：仓库根那份交接笔记是有意不入库的，不该挡推送
$dirty = git status --porcelain --untracked-files=no
if ($dirty) {
    Write-Host "[中止] 工作区不干净，先提交或 stash：" -ForegroundColor Red
    $dirty | Select-Object -First 10 | ForEach-Object { Write-Host "   $_" }
    exit 1
}
$head = (git rev-parse HEAD).Trim()
$ver = (Select-String -Path "SKILL.md" -Pattern '^version:\s*(\S+)' | Select-Object -First 1).Matches.Groups[1].Value
Write-Host "   HEAD   : $head"
Write-Host "   版本   : v$ver"

$badTags = @()
$tags = @(git tag --list)
foreach ($t in $tags) {
    $c = (git rev-list -n 1 $t).Trim()
    git merge-base --is-ancestor $c $head 2>$null
    if ($LASTEXITCODE -ne 0) { $badTags += "$t -> $c" }
}
if ($badTags.Count -gt 0) {
    Write-Host "[中止] 以下 tag 不在 main 链上，推上去会把旧历史带回来：" -ForegroundColor Red
    $badTags | ForEach-Object { Write-Host "   $_" -ForegroundColor Red }
    exit 1
}
Write-Host "   tag    : $($tags.Count) 个，全部在 main 链上 ✔"

Write-Host "== 2. 远端状态 ==" -ForegroundColor Cyan
$remoteRefs = git @tls ls-remote --heads $Remote 2>&1
if ($LASTEXITCODE -ne 0) {
    Write-Host "[中止] 连不上远端 $Remote（网络/TLS），稍后重试" -ForegroundColor Red
    exit 1
}
if ($remoteRefs) {
    Write-Host "   远端现有分支：" -ForegroundColor Yellow
    $remoteRefs | ForEach-Object { Write-Host "     $_" }
    Write-Host "   如果这是重建后的空仓库，这里应该是空的。若仍非空，说明还没删干净。" -ForegroundColor Yellow
} else {
    Write-Host "   远端为空（重建后的状态）✔"
}

Write-Host "== 3. 将执行 ==" -ForegroundColor Cyan
Write-Host "   git $($tls -join ' ') push $Remote main"
if (-not $SkipTags) {
    Write-Host "   逐个推 $($tags.Count) 个 tag（每个都会触发一次 release 流水线）"
}

if (-not $Run) {
    Write-Host ""
    Write-Host "== 干跑结束；加 -Run 才真的推 ==" -ForegroundColor Green
    exit 0
}

Write-Host "== 4. 推 main ==" -ForegroundColor Cyan
git @tls push $Remote main
if ($LASTEXITCODE -ne 0) { Write-Host "[失败] main 没推上去" -ForegroundColor Red; exit 1 }

$failed = @()
if (-not $SkipTags) {
    Write-Host "== 5. 逐个推 tag ==" -ForegroundColor Cyan
    $i = 0
    foreach ($t in $tags) {
        $i++
        $out = git @tls push $Remote "refs/tags/$t" 2>&1
        if ($LASTEXITCODE -ne 0) { $failed += $t; Write-Host ("   [{0}/{1}] {2}  失败" -f $i, $tags.Count, $t) -ForegroundColor Yellow }
        else { Write-Host ("   [{0}/{1}] {2}  OK" -f $i, $tags.Count, $t) -ForegroundColor DarkGray }
    }
}

Write-Host "== 6. 复核 ==" -ForegroundColor Cyan
$rHead = (git @tls ls-remote --heads $Remote main 2>&1 | ForEach-Object { ($_ -split '\s+')[0] })
Write-Host "   远端 main: $rHead"
Write-Host "   本地 HEAD: $head"
if ($rHead -ne $head) { Write-Host "   [注意] 远端 main 与本地 HEAD 不一致" -ForegroundColor Yellow }
$rTags = @(git @tls ls-remote --tags $Remote 2>&1 | Where-Object { $_ -notmatch '\^\{\}' })
Write-Host "   远端 tag : $($rTags.Count) 个（白名单 $($tags.Count) 个）"

if ($failed.Count -gt 0) {
    Write-Host "[部分失败] 重跑：针对这几个 tag 再推一次" -ForegroundColor Yellow
    $failed | ForEach-Object { Write-Host "   git $($tls -join ' ') push $Remote refs/tags/$_" }
    exit 1
}
Write-Host ""
Write-Host "[完成] 去 GitHub 看：仓库页 Contributors 应只剩 1 个。" -ForegroundColor Green
Write-Host "       若仍显示 2，那是页面缓存——用无痕窗口打开，或等几分钟。" -ForegroundColor Green
