# Checks the EBS MCP setup step by step: config file, network route to the
# database (VPN), then a real login with ebs_health_check.
# Run:  powershell -ExecutionPolicy Bypass -File setup\check_connection.ps1

$ErrorActionPreference = "Stop"
$root   = Split-Path $PSScriptRoot -Parent
$python = Join-Path $root ".venv\Scripts\python.exe"
$config = Join-Path $HOME ".ebs-query\config.yaml"

Write-Host "1) Config file" -ForegroundColor Cyan
if (-not (Test-Path $config)) { Write-Host "   Missing $config"; exit 1 }
$dsnLine = (Select-String -Path $config -Pattern '^\s*dsn:\s*"?([^"#]+)' | Select-Object -First 1)
$dsn = $dsnLine.Matches[0].Groups[1].Value.Trim()
if ($dsn -match '<') { Write-Host "   dsn still has a placeholder: $dsn"; exit 1 }
Write-Host "   dsn = $dsn"

Write-Host "2) Network route to the database (VPN must be on)" -ForegroundColor Cyan
$hostPart, $rest = $dsn -split ':', 2
$port = ($rest -split '/')[0]
$ok = Test-NetConnection -ComputerName $hostPart -Port ([int]$port) -WarningAction SilentlyContinue
if (-not $ok.TcpTestSucceeded) {
    Write-Host "   Cannot reach $hostPart port $port. Check the VPN, or ask the DBA/network team to open it for your VPN address." -ForegroundColor Yellow
    exit 1
}
Write-Host "   Reachable."

Write-Host "3) Database login + EBS health check" -ForegroundColor Cyan
& $python -c "import json; from ebs_query_mcp import server; print(json.dumps(server.ebs_health_check(), indent=2, default=str))"
