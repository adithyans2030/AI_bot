# Starts AI Co-host for a live demo: checks Ollama is on the GPU, warms the
# model, builds the frontend, starts the backend with demo timings and opens
# the app. Run from the repo root:  powershell -ExecutionPolicy Bypass -File demo.ps1
#
# Demo timings apply to this run only (nothing in backend/.env changes):
# Alina may ask every 45 s instead of every 90 s, so the audience sees her
# act within a short demo.

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$model = "gemma2:2b"

function Say($text, $color = "Gray") { Write-Host $text -ForegroundColor $color }

# 1. Ollama
Say "1/5  Checking Ollama..."
try { Invoke-RestMethod http://localhost:11434/api/version -TimeoutSec 5 | Out-Null }
catch { Say "Ollama is not running. Open the Ollama app, then run this again." Red; exit 1 }

# 2. Load the model and keep it loaded for 3 hours, so the first question isn't slow.
Say "2/5  Loading $model (up to a minute the first time)..."
$body = @{ model = $model; prompt = "Say OK."; stream = $false; keep_alive = "3h"; options = @{ num_predict = 2 } } | ConvertTo-Json
Invoke-RestMethod http://localhost:11434/api/generate -Method Post -Body $body -ContentType "application/json" -TimeoutSec 180 | Out-Null
$ps = (ollama ps | Out-String)
if ($ps -match "100% GPU") { Say "     $model is on the GPU." Green }
else {
  Say "     WARNING: $model is not fully on the GPU, so questions will take 20-70 s instead of 2-8 s." Yellow
  Say "     Fix: right-click the Ollama icon in the taskbar tray > Quit Ollama, open Ollama again, run this script again." Yellow
  Say $ps
}

# Moodle (Docker): Alina reads course CS302's notes from it. Without it the
# demo still works on a saved unit.
$appUrl = "http://localhost:8000/app"
$moodle = curl.exe --noproxy "*" -s -m 5 -o NUL -w "%{http_code}" http://localhost:8080/login/index.php
if ($moodle -eq "200") {
  Say "     Moodle is running: Alina will use CS302's notes from it." Green
  $appUrl = "http://localhost:8000/app?course=2"
} else {
  Say "     Moodle isn't answering on port 8080 (start Docker Desktop and the vivaiq-moodle container)." Yellow
  Say "     Carrying on with the saved units instead." Yellow
}

# 3. Frontend
Say "3/5  Building the app..."
Push-Location "$root\frontend"
npm run build --silent | Out-Null
$built = $LASTEXITCODE
Pop-Location
if ($built -ne 0) { Say "Building the frontend failed. Run 'npm run build' in frontend\ to see why." Red; exit 1 }

# 4. Backend
Say "4/5  Starting the server..."
$busy = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue
if ($busy) { Say "Port 8000 is already in use (process $($busy[0].OwningProcess)). Close that server window first." Red; exit 1 }
$env:MIN_SECONDS_BETWEEN_QUESTIONS = "45"
$env:FIRST_QUESTION_AFTER_SECONDS = "20"
$env:MAX_QUESTIONS_PER_HOUR = "30"
$env:MEETING_BOT_PROVIDER = "simulated"
$env:LLM_MODEL = $model
$env:CONTROLLER_MODEL = $model
Start-Process -FilePath "$root\backend\.venv\Scripts\python.exe" `
  -ArgumentList "-m", "uvicorn", "app.main:app", "--port", "8000" `
  -WorkingDirectory "$root\backend"
$up = $false
# curl.exe, not Invoke-RestMethod: on this laptop Invoke-RestMethod times out
# against a local server that is running fine.
$clock = [Diagnostics.Stopwatch]::StartNew()
while ($clock.Elapsed.TotalSeconds -lt 180) {
  $health = curl.exe --noproxy "*" -s -m 2 http://127.0.0.1:8000/health
  if ($health -match '"ok"') { $up = $true; break }
  Start-Sleep 1
}
if (-not $up) { Say "The server didn't start. Look at the server window for the error." Red; exit 1 }

# 5. The embedding model loads in the background at start-up; give it a moment.
Say "5/5  Warming up..."
Start-Sleep 20
if (-not $env:DEMO_NO_BROWSER) { Start-Process $appUrl }
Say ""
Say "Ready: $appUrl" Green
Say "Leave the server window open during the demo. Close it to stop."
