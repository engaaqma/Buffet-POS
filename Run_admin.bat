@'
@echo off
chcp 65001 >nul
cd /d "D:\Personal Prejects\Buffet"
start "" "http://127.0.0.1:5001"
python -m web_admin.app
pause
'@ | Out-File -FilePath "run_admin.bat" -Encoding utf8