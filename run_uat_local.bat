@echo off
rem Runs the cloud version on this PC against the UAT Supabase project.
if not exist .env.uat (
  echo .env.uat not found. Copy .env.uat.example to .env.uat and fill in the UAT keys.
  pause
  exit /b 1
)
for /f "usebackq eol=# tokens=1,* delims==" %%A in (".env.uat") do set "%%A=%%B"
echo Starting SoniScript in cloud mode (%APP_ENV%) at http://localhost:8000
python -m uvicorn main:app --host 127.0.0.1 --port 8000
pause
