Set-Location $PSScriptRoot    # 어디서 실행해도 server 기준
$env:VESALAMP_PORT="8000"      # RCS 백엔드 LAMP_API_URL 기본값(http://127.0.0.1:8000)과 맞춤
$env:PYTHONIOENCODING="utf-8"  # 한글 로그 깨짐 방지
& "$PSScriptRoot\venv\Scripts\python.exe" api.py
