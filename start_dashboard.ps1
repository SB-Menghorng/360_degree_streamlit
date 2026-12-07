param(
    [switch]$LocalOnly
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot

$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    Write-Error "Virtual environment not found at $PythonExe"
    exit 1
}

$EnvFile = Join-Path $ProjectRoot ".env"
$EnvMap = @{}
if (Test-Path $EnvFile) {
    foreach ($rawLine in Get-Content $EnvFile -Encoding UTF8) {
        $line = $rawLine.Trim()
        if (-not $line -or $line.StartsWith("#") -or -not $line.Contains("=")) {
            continue
        }
        $parts = $line.Split("=", 2)
        $k = $parts[0].Trim()
        $v = $parts[1].Trim().Trim('"').Trim("'")
        if ($k) {
            $EnvMap[$k] = $v
        }
    }
}

$ViewerPw = $EnvMap["STREAMLIT_VIEWER_PASSWORD"]
$AdminPw = $EnvMap["STREAMLIT_ADMIN_PASSWORD"]
if (-not $ViewerPw -and -not $AdminPw) {
    Write-Error "Refusing to start: set STREAMLIT_VIEWER_PASSWORD or STREAMLIT_ADMIN_PASSWORD in .env first."
    exit 1
}

$Port = 8501
if ($EnvMap["STREAMLIT_PORT"]) {
    $parsedPort = 0
    if ([int]::TryParse($EnvMap["STREAMLIT_PORT"], [ref]$parsedPort) -and $parsedPort -gt 0) {
        $Port = $parsedPort
    }
}
$NgrokDomain = $EnvMap["NGROK_DOMAIN"]

$StreamlitArgs = @(
    "-m", "streamlit", "run", "app.py",
    "--server.address", "127.0.0.1",
    "--server.port", "$Port",
    "--server.headless", "true",
    "--browser.gatherUsageStats", "false"
)

Write-Host "Starting Streamlit on http://127.0.0.1:$Port ..." -ForegroundColor Cyan
$StreamlitProc = Start-Process -FilePath $PythonExe -ArgumentList $StreamlitArgs -WorkingDirectory $ProjectRoot -PassThru

try {
    Start-Sleep -Seconds 2
    if ($StreamlitProc.HasExited) {
        Write-Error "Streamlit exited prematurely with code $($StreamlitProc.ExitCode)."
        exit 1
    }

    if ($LocalOnly) {
        Write-Host "Local-only mode active: http://127.0.0.1:$Port (Press Ctrl+C to stop)" -ForegroundColor Green
        Wait-Process -Id $StreamlitProc.Id
    }
    else {
        $LocalNgrok = Join-Path $ProjectRoot ".venv\Scripts\ngrok.exe"
        if (Test-Path $LocalNgrok) {
            $NgrokExe = $LocalNgrok
        }
        else {
            $NgrokCmd = Get-Command ngrok -ErrorAction SilentlyContinue
            if (-not $NgrokCmd) {
                Write-Error "ngrok was not found on PATH. Install ngrok or run with -LocalOnly."
                exit 1
            }
            $NgrokExe = $NgrokCmd.Source
        }
        Write-Host "Starting ngrok tunnel for 127.0.0.1:$Port (Press Ctrl+C to close tunnel and stop dashboard)..." -ForegroundColor Green
        if ($NgrokDomain) {
            & $NgrokExe http "--url=$NgrokDomain" "127.0.0.1:$Port"
        }
        else {
            & $NgrokExe http "127.0.0.1:$Port"
        }
    }
}
finally {
    if ($StreamlitProc -and -not $StreamlitProc.HasExited) {
        Write-Host "Stopping Streamlit server (PID $($StreamlitProc.Id))..." -ForegroundColor Yellow
        Stop-Process -Id $StreamlitProc.Id -Force -ErrorAction SilentlyContinue
    }
}
