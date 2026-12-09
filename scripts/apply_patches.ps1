<#
.SYNOPSIS
Creates a branch in a Chromium src checkout and applies the unified ADBS/RTWQ scheduler patch.
Compatible with Windows PowerShell 5.1 and PowerShell 7+.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ChromiumSrc,

    [string]$BranchName = "unified-adbs-rtwq",

    [string]$BaseCommit = "e67f4ba268d8ab51eec526dd7e1a7b09a4ffd1b1",

    [switch]$SkipCheckout,

    [switch]$ApplyWinSdk26100Compat,

    [switch]$ApplyPhase4PerfTweaks,

    [switch]$ApplyIntelLnlOpt
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$SchedulerPatch = Join-Path $RepoRoot "patches\unified_adbs_rtwq_scheduler.patch"
$SdkCompatPatch = Join-Path $RepoRoot "patches\win_sdk_26100_compat.patch"
$PerfTweaksPatch = Join-Path $RepoRoot "patches\optional_perf_tweaks.patch"
$IntelLnlPatch = Join-Path $RepoRoot "patches\optional_x86_64_v3_lnl.patch"

if (-not (Test-Path -LiteralPath $SchedulerPatch)) {
    throw "Scheduler patch not found: $SchedulerPatch"
}
if ($ApplyWinSdk26100Compat -and -not (Test-Path -LiteralPath $SdkCompatPatch)) {
    throw "Windows SDK compat patch not found: $SdkCompatPatch"
}
if ($ApplyPhase4PerfTweaks -and -not (Test-Path -LiteralPath $PerfTweaksPatch)) {
    throw "Phase 4 perf tweaks patch not found: $PerfTweaksPatch"
}
if ($ApplyIntelLnlOpt -and -not (Test-Path -LiteralPath $IntelLnlPatch)) {
    throw "Intel LNL opt patch not found: $IntelLnlPatch"
}

$ResolvedSrc = (Resolve-Path -LiteralPath $ChromiumSrc).Path
if (-not (Test-Path -LiteralPath (Join-Path $ResolvedSrc ".git"))) {
    throw "Target directory does not appear to be a Chromium git checkout (.git missing): $ResolvedSrc"
}

$gitCmd = Get-Command git -ErrorAction SilentlyContinue
if (-not $gitCmd) {
    throw "git executable not found on PATH."
}

$status = & git -C $ResolvedSrc status --porcelain
if ($LASTEXITCODE -ne 0) {
    throw "git status failed in $ResolvedSrc"
}
if ($status) {
    throw "Chromium src working tree is not clean. Commit or stash existing changes before applying patches.`n$status"
}

if (-not $SkipCheckout) {
    $existingBranch = & git -C $ResolvedSrc branch --list $BranchName
    if ($existingBranch) {
        throw "Branch '$BranchName' already exists in $ResolvedSrc. Delete/switch it or pass -SkipCheckout / a new -BranchName."
    }
    Write-Host "Creating branch '$BranchName' at $BaseCommit..."
    & git -C $ResolvedSrc checkout -b $BranchName $BaseCommit
    if ($LASTEXITCODE -ne 0) {
        throw "git checkout -b $BranchName $BaseCommit failed."
    }
} else {
    $head = (& git -C $ResolvedSrc rev-parse --short HEAD).Trim()
    Write-Host "Skipping checkout; applying onto current HEAD ($head)..."
}

Write-Host "Applying $SchedulerPatch (git apply --3way)..."
& git -C $ResolvedSrc apply --3way $SchedulerPatch
if ($LASTEXITCODE -ne 0) {
    throw "Failed to apply $SchedulerPatch"
}

if ($ApplyWinSdk26100Compat) {
    Write-Host "Applying $SdkCompatPatch..."
    & git -C $ResolvedSrc apply --3way $SdkCompatPatch
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to apply $SdkCompatPatch"
    }
}

if ($ApplyPhase4PerfTweaks) {
    Write-Host "Applying $PerfTweaksPatch..."
    & git -C $ResolvedSrc apply --3way $PerfTweaksPatch
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to apply $PerfTweaksPatch"
    }
}

if ($ApplyIntelLnlOpt) {
    Write-Host "Applying $IntelLnlPatch..."
    & git -C $ResolvedSrc apply --3way $IntelLnlPatch
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to apply $IntelLnlPatch"
    }
}

Write-Host ""
Write-Host "Patches applied cleanly to $ResolvedSrc." -ForegroundColor Green
Write-Host "Next steps:"
Write-Host "  1. Copy $(Join-Path $RepoRoot 'configs\args.release_pgo.gn') to $ResolvedSrc\out\Release_PGO\args.gn"
Write-Host "  2. Set DEPOT_TOOLS_WIN_TOOLCHAIN=0, GYP_MSVS_VERSION=2026, GYP_DEFINES=""target_arch=x64"""
Write-Host "  3. Run: gn gen out\Release_PGO"
Write-Host "  4. Run: autoninja -C out\Release_PGO chrome"
