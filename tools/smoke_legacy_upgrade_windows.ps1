param([ValidateSet("1.0.3", "1.2.1", "1.3.0", "1.4.0", "1.4.1", "1.4.2", "1.4.3", "1.4.4")][string]$PreviousVersion = "1.0.3")
$ErrorActionPreference = 'Stop'
Set-Location (Resolve-Path (Join-Path $PSScriptRoot '..'))
$successor = (Resolve-Path 'pc_client/build/PowerModule-PC.exe').Path
$next = python -c "from pc_client.version import PC_VERSION; print(PC_VERSION)"
if ($LASTEXITCODE -ne 0 -or $next -notmatch '^\d+\.\d+\.\d+$') { throw 'Unexpected successor version for native migration smoke.' }
$root = Join-Path ([System.IO.Path]::GetTempPath()) ("pm-legacy-ci-" + [Guid]::NewGuid())
New-Item -ItemType Directory -Path $root | Out-Null

try {
    $oldCommit = @{
        '1.0.3' = '5ec70705de5ed629fa9a12b4960e5bdee4582938'
        '1.2.1' = 'f4d00160e8df08848d47d99ccd893dc22304b7fc'
        '1.3.0' = '5015cf47572ec903f43bf5ab0bf0bbb8b0f3e29f'
        '1.4.0' = '0bbd33ce5a578f812ad8a4ab464083d88f41ce43'
        '1.4.1' = 'f6091bf59237c36f5259341697ce63907c57120f'
        '1.4.2' = '5ebdcbbc522af4ed2e6abe104e5222900ed55cde'
        '1.4.3' = 'f7708aa6eced56139a69d409ba14a37fdcc6f191'
        '1.4.4' = '841112856345c68d4e5d4a110ff49b78120bff16'
    }[$PreviousVersion]
    git fetch --depth 1 origin "refs/tags/pc-v$PreviousVersion"
    if ($LASTEXITCODE -ne 0 -or (git rev-parse 'FETCH_HEAD^{commit}') -ne $oldCommit) {
        throw "The exact official v$PreviousVersion source is unavailable."
    }
    git archive --format zip --output (Join-Path $root 'old.zip') FETCH_HEAD
    if ($LASTEXITCODE -ne 0) { throw 'Could not extract old tagged source.' }
    $oldSource = Join-Path $root 'old'
    Expand-Archive -LiteralPath (Join-Path $root 'old.zip') -DestinationPath $oldSource

    # Keep old update/download/handoff logic byte-for-byte. Only inject the
    # trusted catalog and offline response at the not-yet-public download boundary.
    @'
from hashlib import file_digest
import os
from pathlib import Path
from PySide6.QtCore import QTimer
import pc_client.app as app
from pc_client import online_updates as online

asset = Path(os.environ["PM_CI_NEXT_EXE"])
with asset.open("rb") as source:
    sha = file_digest(source, "sha256").hexdigest()
version = os.environ["PM_CI_NEXT_VERSION"]
url = online.release_url("pc", version)
update = online.parse_catalog({"schema": 1, "kind": "pc", "stable": {
    "version": version, "target": "windows-x64", "url": url, "sha256": sha,
    "size": asset.stat().st_size}}, "pc")
assert online._windows_file_version(asset) == (*online.version_key(version), 0)
def offline_download(requested, hosts, **kwargs):
    assert requested == url and hosts == online.DOWNLOAD_HOSTS
    return asset.open("rb")
online._open = offline_download

class HarnessWindow(app.Window):
    def __init__(self):
        super().__init__()
        QTimer.singleShot(0, self.run_migration)

    def run_migration(self):
        dialog = app.UpdateDialog(self, None)
        self.update_dialog = dialog
        dialog.checked = {"pc": (update, ""), "firmware": (None, "")}
        dialog._render()
        dialog.show()
        dialog.buttons["pc"].click()

app.Window = HarnessWindow
raise SystemExit(app.main())
'@ | Set-Content -Encoding utf8 (Join-Path $oldSource 'pc_client\__main__.py')
    Push-Location $oldSource
    try {
        & .\tools\build_pc_windows.ps1
        $oldBuilt = (Resolve-Path 'pc_client/build/PowerModule-PC.exe').Path
    } finally { Pop-Location }

    $env:PM_CI_NEXT_EXE = $successor
    $env:PM_CI_NEXT_VERSION = $next
    $newHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $successor).Hash
    $previousNames = @('PowerModule-PC.exe')
    if ($PreviousVersion -eq '1.0.3') { $previousNames += 'PowerModule-PC-v1.0.3.exe' }
    foreach ($previousName in $previousNames) {
        $location = Join-Path $root ("install-" + [guid]::NewGuid())
        New-Item -ItemType Directory -Path $location | Out-Null
        $previous = Join-Path $location $previousName
        $canonical = Join-Path $location 'PowerModule-PC.exe'
        $transaction = Join-Path $location ".PowerModule-update-$PreviousVersion"
        $shell = New-Object -ComObject WScript.Shell
        $shortcutPath = Join-Path $location 'PowerModule.lnk'
        $marker = Join-Path $location 'canonical-gui.txt'
        $shortcut = $shell.CreateShortcut($shortcutPath)
        $shortcut.TargetPath = $canonical
        $shortcut.Arguments = '--release-smoke-test "{0}"' -f $marker
        $shortcut.Save()
        Copy-Item -LiteralPath $oldBuilt -Destination $previous
        $proc = Start-Process $previous -PassThru
        $deadline = [DateTime]::UtcNow.AddSeconds(110)
        $found = $false
        try {
            while ([DateTime]::UtcNow -lt $deadline) {
                # v1.4.3 introduced the versioned handoff. Do not count a
                # transient file replacement before the new GUI acknowledges it.
                if (([version]$PreviousVersion -lt [version]'1.4.3' -or -not (Test-Path -LiteralPath $transaction)) -and
                    (Test-Path -LiteralPath $canonical) -and
                    (Get-FileHash -Algorithm SHA256 -LiteralPath $canonical).Hash -eq $newHash) {
                    $found = $true
                    break
                }
                Start-Sleep -Milliseconds 200
            }
            if (-not $found) { throw "Legacy migration did not restore canonical path from $previousName." }
            if ($shell.CreateShortcut($shortcutPath).TargetPath -ne $canonical) {
                throw 'Desktop shortcut target changed.'
            }
            Start-Process -FilePath $shortcutPath
            $launchDeadline = [DateTime]::UtcNow.AddSeconds(45)
            while (-not (Test-Path -LiteralPath $marker) -and [DateTime]::UtcNow -lt $launchDeadline) {
                Start-Sleep -Milliseconds 150
            }
            if (-not (Test-Path -LiteralPath $marker) -or (Get-Content -Raw $marker) -ne $next) {
                throw "Restored shortcut does not launch new GUI for $previousName."
            }
            Write-Output "Canonical shortcut verified for $previousName"
        } finally {
            Get-Process -Name 'PowerModule-PC*' -ErrorAction SilentlyContinue | Where-Object {
                $processPath = $_.Path
                $processPath -and $processPath.StartsWith($location + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)
            } | Stop-Process -Force -ErrorAction SilentlyContinue
        }
    }
} finally {
    Remove-Item Env:PM_CI_NEXT_EXE, Env:PM_CI_NEXT_VERSION -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
}
