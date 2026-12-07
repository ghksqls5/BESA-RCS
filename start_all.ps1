# 백엔드(8002) · 램프 서버(8000) · 프론트(3000)를 각각 새 PowerShell 창으로 실행.
# 이미 떠 있는 서버는 건너뜀 (포트 기준). 끄려면 stop_all.ps1 또는 각 창 닫기.
$root = $PSScriptRoot

function Test-Port([int]$port) {
    [bool](Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)
}

function Start-Window([string]$title, [int]$port, [string]$command) {
    if (Test-Port $port) {
        Write-Host "[$title] 이미 실행 중 (포트 $port) — 건너뜀"
        return
    }
    $script = "`$Host.UI.RawUI.WindowTitle = '$title'; $command"
    Start-Process powershell -ArgumentList @("-NoExit", "-ExecutionPolicy", "Bypass", "-Command", $script)
    Write-Host "[$title] 시작 (포트 $port)"
}

Start-Window "RCS 백엔드 :8002" 8002 "& '$root\BackEnd\run_local.ps1'"
Start-Window "램프 서버 :8000"  8000 "& '$root\server\run_lamp.ps1'"
Start-Window "RCS 프론트 :3000" 3000 "Set-Location '$root\frontend'; npm run dev"
