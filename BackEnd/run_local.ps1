Set-Location $PSScriptRoot    # 어디서 실행해도 BackEnd 기준
$env:DB_NAME="rcs_vesa_db"
$env:DB_HOST="127.0.0.1"      # 로컬
$env:DB_USER="root"
$env:DB_PASSWORD="1234"
& "$PSScriptRoot\venv\Scripts\python.exe" -m uvicorn app.main:app --reload --host 0.0.0.0 --port 8002
