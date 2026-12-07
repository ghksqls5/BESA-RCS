# BESA RCS 현장 서버 배포 — 노트북에서 이미지 빌드 → 서버로 전송 → 교체 → 동작 확인
#
#   .\서버배포.ps1 -Version 1.0             # 빌드 + 전송 + 교체
#   .\서버배포.ps1 -Version 1.0 -Rollback   # 빌드 없이, 서버에 남아 있는 1.0 으로 되돌리기
#
# 서버에는 소스가 없고 이미지 + deploy/docker-compose.yml + .env + data/ 만 있다.
# 교체 직전에 서버 DB 를 backup/ 에 자동 백업한다 (DB 는 절대 노트북 것으로 덮어쓰지 않음).
# 전제: 노트북 Docker Desktop 실행 중, 서버에 SSH 키 접속 가능.
param(
    [Parameter(Mandatory = $true)][string]$Version,
    [string]$Server = "besa@192.168.30.53",
    [string]$ApiUrl = "http://192.168.30.53:8002",
    [string]$RemoteDir = "/home/besa/besa-rcs",
    [switch]$Rollback,
    [switch]$SkipBuild   # 이미지가 이미 빌드돼 있으면 빌드 생략 (전송 실패 후 재시도용)
)
# Stop 이면 PowerShell 5 가 docker 진행 출력(stderr)을 오류로 취급해 중단함 → 종료코드로만 판정(Check)
$ErrorActionPreference = "Continue"
$OutputEncoding = New-Object System.Text.UTF8Encoding $false   # ssh 로 보내는 명령의 한글 깨짐 방지
Set-Location $PSScriptRoot
$serverIp = ($Server -split "@")[-1]
$images = @("besa-backend:$Version", "besa-frontend:$Version", "besa-lamp:$Version")

function Step($msg) { Write-Host ""; Write-Host "== $msg" -ForegroundColor Cyan }
function Check($what) { if ($LASTEXITCODE -ne 0) { throw "$what 실패 (exit $LASTEXITCODE)" } }
function Remote([string]$script) {
    # 여러 줄 bash 를 표준입력으로 전달 (Windows 줄바꿈 제거)
    $script | ssh -o BatchMode=yes $Server "sed '1s/^\xEF\xBB\xBF//' | tr -d '\r' | bash -s"
    Check "서버 명령"
}

$started = Get-Date

if (-not $Rollback) {
    Step "1/5 이미지 빌드 (버전 $Version, API $ApiUrl)"
    docker version --format "{{.Server.Version}}" *> $null
    if ($LASTEXITCODE -ne 0) { throw "Docker Desktop 이 꺼져 있습니다. 실행 후 다시 시도하세요." }
    if ($SkipBuild) {
        foreach ($i in $images) { docker image inspect $i *> $null; Check "로컬 이미지 $i 확인" }
        Write-Host "  빌드 생략 (-SkipBuild)"
    } else {
        docker build -t "besa-backend:$Version" BackEnd; Check "백엔드 빌드"
        docker build -t "besa-frontend:$Version" --build-arg "NEXT_PUBLIC_API_URL=$ApiUrl" frontend; Check "프론트 빌드"
        docker build -t "besa-lamp:$Version" server; Check "램프 서버 빌드"
    }

    Step "2/5 서버로 전송 ($Server)"
    $onServer = ssh -o BatchMode=yes $Server "for i in $($images -join ' '); do docker image inspect `$i >/dev/null 2>&1 || echo missing; done"
    if ($SkipBuild -and $LASTEXITCODE -eq 0 -and -not $onServer) {
        Write-Host "  서버에 $Version 이미지가 이미 있음 — 전송 생략"
    } else {
    # Wi-Fi 로 스트림 전송하면 중간에 끊겼을 때 처음부터 다시 해야 함(2026-12-01 Connection reset)
    # → 파일로 저장(gzip) → scp 전송(최대 3회 재시도) → 서버에서 docker load
    $tar = Join-Path $env:TEMP "besa-images-$Version.tar.gz"
    # PowerShell 파이프는 바이너리를 깨뜨리므로 cmd 파이프 사용
    $gzip = @("$env:ProgramFiles\Git\usr\bin\gzip.exe", "gzip") | Where-Object { Get-Command $_ -ErrorAction SilentlyContinue } | Select-Object -First 1
    if ($gzip) { cmd /c "docker save $($images -join ' ') | `"$gzip`" -1 > `"$tar`"" }
    if (-not $gzip -or $LASTEXITCODE -ne 0 -or -not (Test-Path $tar) -or (Get-Item $tar).Length -lt 1MB) {
        cmd /c "docker save -o `"$tar`" $($images -join ' ')"; Check "이미지 저장"
    }
    Write-Host ("  이미지 파일 {0:N0} MB" -f ((Get-Item $tar).Length / 1MB))
    $sent = $false
    for ($try = 1; $try -le 3 -and -not $sent; $try++) {
        scp -o BatchMode=yes -o ServerAliveInterval=15 $tar "${Server}:/tmp/besa-images.tar.gz"
        if ($LASTEXITCODE -eq 0) { $sent = $true } else { Write-Host "  전송 실패 — 재시도 $try/3" -ForegroundColor Yellow; Start-Sleep 5 }
    }
    if (-not $sent) { throw "이미지 전송 실패 (3회)" }
    ssh -o BatchMode=yes $Server "f=/tmp/besa-images.tar.gz; (gzip -t `$f 2>/dev/null && gunzip -c `$f || cat `$f) | docker load && rm -f `$f"
    Check "이미지 로드"
    Remove-Item $tar -ErrorAction SilentlyContinue
    }
} else {
    Step "1-2/5 되돌리기 — 빌드·전송 생략 (서버의 $Version 사용)"
    Remote "for i in $($images -join ' '); do docker image inspect `$i >/dev/null 2>&1 || { echo `"서버에 `$i 없음`"; exit 1; }; done"
}

Step "3/5 서버 설정 갱신"
ssh -o BatchMode=yes $Server "mkdir -p $RemoteDir"; Check "폴더 생성"
scp -q -o BatchMode=yes deploy/docker-compose.yml deploy/server_update.sh deploy/db_backup.sh "${Server}:$RemoteDir/"; Check "compose 전송"
# DB 변경 SQL (deploy/migrations/*.sql) — 서버 쪽 폴더를 노트북과 똑같이 맞춘다
ssh -o BatchMode=yes $Server "rm -rf $RemoteDir/migrations && mkdir -p $RemoteDir/migrations"; Check "migrations 폴더"
$sqls = @(Get-ChildItem deploy/migrations -Filter *.sql -ErrorAction SilentlyContinue | Sort-Object Name)
if ($sqls.Count -gt 0) {
    scp -q -o BatchMode=yes ($sqls | ForEach-Object { $_.FullName }) "${Server}:$RemoteDir/migrations/"; Check "migrations 전송"
}
Write-Host "  DB 변경 파일 $($sqls.Count)개 전송"
Remote @"
set -e
cd $RemoteDir
mkdir -p data/static data/lamp backup
[ -f data/default_area.json ] || echo '{}' > data/default_area.json
[ -f .env ] || printf 'DB_USER=root\nDB_PASSWORD=1234\nDB_NAME=rcs_vesa_db\n' > .env
grep -q '^VERSION=' .env && sed -i 's/^VERSION=.*/VERSION=$Version/' .env || echo 'VERSION=$Version' >> .env
grep '^VERSION=' .env
"@

Step "4/5 DB 백업 → DB 변경 적용 → 교체"
$skip = if ($Rollback) { "--skip-migrations" } else { "" }
Remote "cd $RemoteDir && sed -i 's/\r$//' server_update.sh && bash server_update.sh $Version $skip"

Step "5/5 동작 확인"
$targets = [ordered]@{
    "백엔드 :8002" = "http://${serverIp}:8002/ping"
    "프론트 :3002" = "http://${serverIp}:3002/"
    "램프   :8000" = "http://${serverIp}:8000/boards"
}
$deadline = (Get-Date).AddSeconds(120)
$ok = @{}
while ((Get-Date) -lt $deadline -and $ok.Count -lt $targets.Count) {
    foreach ($k in $targets.Keys) {
        if ($ok.ContainsKey($k)) { continue }
        try {
            $r = Invoke-WebRequest $targets[$k] -UseBasicParsing -TimeoutSec 5
            $ok[$k] = $r.StatusCode
        } catch { }
    }
    if ($ok.Count -lt $targets.Count) { Start-Sleep -Seconds 3 }
}
foreach ($k in $targets.Keys) {
    if ($ok.ContainsKey($k)) { Write-Host "  [정상] $k" -ForegroundColor Green }
    else { Write-Host "  [응답 없음] $k  → 서버에서: cd $RemoteDir; docker compose logs --tail 50" -ForegroundColor Red }
}
$sec = [int]((Get-Date) - $started).TotalSeconds
Write-Host ""
Write-Host "배포 버전 $Version 완료 ($sec 초)" -ForegroundColor Cyan
