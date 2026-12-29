param(
    [switch]$ShowChat,
    [switch]$ListOnly,
    [string]$ConfigPath = (Join-Path $PSScriptRoot 'locations.json')
)

$ErrorActionPreference = 'Stop'

function Get-RivuletVersion([string]$Executable) {
    $process = New-Object System.Diagnostics.Process
    $process.StartInfo.FileName = $Executable
    $process.StartInfo.Arguments = '--version'
    $process.StartInfo.UseShellExecute = $false
    $process.StartInfo.CreateNoWindow = $true
    $process.StartInfo.RedirectStandardOutput = $true
    $process.StartInfo.RedirectStandardError = $true
    try {
        [void]$process.Start()
        $outputTask = $process.StandardOutput.ReadToEndAsync()
        $errorTask = $process.StandardError.ReadToEndAsync()
        if (-not $process.WaitForExit(15000)) {
            $process.Kill()
            return $null
        }
        $output = $outputTask.Result.Trim()
        if ($process.ExitCode -ne 0 -or $output -notmatch '^\d+\.\d+\.\d+$') {
            return $null
        }
        return [version]$output
    } catch {
        return $null
    } finally {
        $process.Dispose()
    }
}

$config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
$candidates = @{}
foreach ($exe in @($config.executables)) {
    if ($exe -and [IO.Path]::GetFileName($exe) -ieq 'Rivulet.exe') { $candidates[$exe] = $null }
}
foreach ($root in @($config.roots)) {
    if (-not (Test-Path -LiteralPath $root -PathType Container)) { continue }
    foreach ($dir in Get-ChildItem -LiteralPath $root -Directory -ErrorAction SilentlyContinue) {
        if ($dir.Name -match '^rivulet-(\d+\.\d+\.\d+)$') {
            $expected = [version]$Matches[1]
            if ($expected -ge [version]'0.9.8') {
                $candidates[(Join-Path $dir.FullName 'Rivulet\Rivulet.exe')] = $expected
            }
        }
    }
}
$found = @()
foreach ($candidate in $candidates.Keys) {
    if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
    $version = Get-RivuletVersion $candidate
    if ($null -ne $version -and $version -ge [version]'0.9.8' -and
        ($null -eq $candidates[$candidate] -or $version -eq $candidates[$candidate])) {
        $found += [pscustomobject]@{
            Path = (Get-Item -LiteralPath $candidate).FullName
            Version = $version
            Modified = (Get-Item -LiteralPath $candidate).LastWriteTimeUtc
            Preferred = $candidate -match '\\rivulet-current\\Rivulet\\Rivulet\.exe$'
        }
    }
}
$latest = $found | Sort-Object @{Expression='Version';Descending=$true}, @{Expression='Preferred';Descending=$true}, @{Expression='Modified';Descending=$true} | Select-Object -First 1
if ($ListOnly) {
    if ($null -eq $latest) { Write-Output 'null' } else {
        @{path=$latest.Path; version=$latest.Version.ToString()} | ConvertTo-Json -Compress
    }
    exit 0
}
if ($null -eq $latest) {
    if ($config.source -and $config.python -and
        (Test-Path -LiteralPath (Join-Path $config.source 'pyproject.toml') -PathType Leaf) -and
        (Test-Path -LiteralPath (Join-Path $config.source 'rivulet\__main__.py') -PathType Leaf) -and
        (Test-Path -LiteralPath $config.python -PathType Leaf)) {
        $arguments = @('-m', 'rivulet', 'desktop')
        if ($ShowChat) { $arguments += '--show-chat' }
        Start-Process -FilePath $config.python -ArgumentList $arguments -WorkingDirectory $config.source
        exit 0
    }
    Add-Type -AssemblyName PresentationFramework
    [void][System.Windows.MessageBox]::Show('未找到可用的 Rivulet 版本，请重新安装快捷方式。', 'Rivulet')
    exit 1
}
# Running applications cannot be upgraded in place. Never terminate a task.
$old = @(Get-CimInstance Win32_Process -Filter "Name = 'Rivulet.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.ExecutablePath -and $_.ExecutablePath -ine $latest.Path -and
        ($candidates.ContainsKey($_.ExecutablePath) -or $_.ExecutablePath -match '\\release-v\d+\.\d+\.\d+\\Rivulet\\Rivulet\.exe$') })
$old += @(Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match '(?i)-m\s+rivulet\s+desktop' })
if ($old.Count -gt 0) {
    Add-Type -AssemblyName PresentationFramework
    [void][System.Windows.MessageBox]::Show(
        '旧版 Rivulet 仍在运行。请先结束任务并退出旧版，再启动新版。', 'Rivulet')
    exit 1
}
$arguments = @('desktop')
if ($ShowChat) { $arguments += '--show-chat' }
Start-Process -FilePath $latest.Path -ArgumentList $arguments -WorkingDirectory (Split-Path $latest.Path) -WindowStyle Hidden
