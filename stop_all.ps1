# 백엔드(8002) · 램프 서버(8000) · 프론트(3000) 종료. 포트를 잡고 있는 프로세스와
# 그 자식(uvicorn reload 워커, next dev 서버)까지 정리한다.
$ports = @{ 8002 = "RCS 백엔드"; 8000 = "램프 서버"; 3000 = "RCS 프론트" }

function Stop-Tree([int]$id) {
    Get-CimInstance Win32_Process -Filter "ParentProcessId=$id" -ErrorAction SilentlyContinue |
        ForEach-Object { Stop-Tree $_.ProcessId }
    Stop-Process -Id $id -Force -ErrorAction SilentlyContinue
}

foreach ($port in $ports.Keys) {
    $owners = (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue).OwningProcess | Sort-Object -Unique
    if (-not $owners) { Write-Host "[$($ports[$port])] 꺼져 있음"; continue }
    foreach ($id in $owners) {
        # uvicorn --reload 는 소켓을 부모(reloader)가 잡고 있으므로 그 부모(venv 런처)까지 올라가 정리
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$id" -ErrorAction SilentlyContinue
        $parent = if ($proc) { Get-CimInstance Win32_Process -Filter "ProcessId=$($proc.ParentProcessId)" -ErrorAction SilentlyContinue }
        if ($parent -and $parent.Name -eq "python.exe") { Stop-Tree $parent.ProcessId } else { Stop-Tree $id }
    }
    Write-Host "[$($ports[$port])] 종료 (포트 $port)"
}
# 포트를 놓친 고아 워커 정리 (reload 워커 / 램프 서버)
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -match 'uvicorn app\.main|spawn_main|api\.py' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
