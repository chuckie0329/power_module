$ErrorActionPreference = 'Stop'
Set-Location (Resolve-Path (Join-Path $PSScriptRoot '..'))
$exe = (Resolve-Path 'pc_client/build/PowerModule-PC.exe').Path
$version = python -c "from pc_client.version import PC_VERSION; print(PC_VERSION)"
if ($LASTEXITCODE -ne 0) { throw 'Cannot read client version.' }

$folder = Join-Path ([System.IO.Path]::GetTempPath()) ("pm-ci-handoff-" + [Guid]::NewGuid())
New-Item -ItemType Directory -Path $folder | Out-Null
$process = $null
try {
    $old = Join-Path $folder 'PowerModule-PC.exe'
    $staging = Join-Path $folder ".PowerModule-download-ci"
    New-Item -ItemType Directory -Path $staging | Out-Null
    $new = Join-Path $staging "PowerModule-PC-v$version.exe"
    Copy-Item -LiteralPath $exe -Destination $old
    Copy-Item -LiteralPath $exe -Destination $new
    New-Item -ItemType File -Path (Join-Path $folder 'smoke-fixture') | Out-Null
    New-Item -ItemType File -Path (Join-Path $folder 'unrelated.exe') | Out-Null
    # A backup from an older release without a cleanup receipt must survive.
    $legacy = Join-Path $folder '.PowerModule-update'
    New-Item -ItemType Directory -Path $legacy | Out-Null
    $backup = Join-Path $legacy 'previous.exe'
    $sentinel = [Guid]::NewGuid().ToString()
    [System.IO.File]::WriteAllText($backup, $sentinel)
    $transaction = Join-Path $folder ".PowerModule-update-$version"
    # The last cancelled attempt left only its abort flag. The same release
    # must be able to start again without touching the unverified legacy backup.
    New-Item -ItemType Directory -Path $transaction | Out-Null
    New-Item -ItemType File -Path (Join-Path $transaction 'abort') | Out-Null
    $marker = Join-Path $folder 'result.txt'

    # Reuse the same installation and staged EXE for two upgrades and a rollback.
    $round = 0
    foreach ($mode in @('success', 'success', 'failure')) {
        $round++
        $env:POWER_MODULE_UPGRADE_SMOKE = $mode
        $process = Start-Process $old -ArgumentList '--release-upgrade-smoke' -PassThru
        if (-not $process.WaitForExit(80000) -or $process.ExitCode -ne 0) {
            throw "Predecessor did not finish its $mode upgrade smoke in round $round."
        }
        $deadline = [DateTime]::UtcNow.AddSeconds(95)
        while (-not (Test-Path -LiteralPath $marker) -and [DateTime]::UtcNow -lt $deadline) {
            Start-Sleep -Milliseconds 100
        }
        if (-not (Test-Path -LiteralPath $marker -PathType Leaf)) {
            throw "Round $round timed out waiting for the $mode handoff result."
        }
        # The successor writes result.txt before its PyInstaller parent exits.
        # Check only this installation and continue as soon as the image is free.
        $deadline = [DateTime]::UtcNow.AddSeconds(15)
        while ($true) {
            try {
                [System.IO.File]::Open($old, 'Open', 'ReadWrite', 'None').Dispose()
                break
            } catch [System.IO.IOException], [System.UnauthorizedAccessException] {
                if ([DateTime]::UtcNow -ge $deadline) { throw }
                Start-Sleep -Milliseconds 100
            }
        }
        $result = Get-Content -LiteralPath $marker -Raw
        $expected = if ($mode -eq 'success') { 'success-replaced-old' } else { 'failure-restored-old' }
        if ($result -ne $expected -or -not (Test-Path -LiteralPath $old) -or
            -not (Test-Path -LiteralPath $new) -or -not (Test-Path -LiteralPath (Join-Path $folder 'unrelated.exe'))) {
            throw "Unexpected $mode upgrade smoke result: $result"
        }
        if (Test-Path -LiteralPath $transaction) {
            throw "Round $round left the $mode upgrade transaction behind."
        }
        if ([System.IO.File]::ReadAllText($backup) -ne $sentinel) {
            throw "Round $round changed the unverified legacy backup."
        }
        Move-Item -LiteralPath $marker -Destination (Join-Path $folder "result-$round.txt")
        Write-Output "Round $round ($mode) verified cleanup and preservation of the legacy backup."
    }
} finally {
    if ($process -and -not $process.HasExited) { Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue }
    Remove-Item Env:POWER_MODULE_UPGRADE_SMOKE -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $folder -Recurse -Force -ErrorAction SilentlyContinue
}
