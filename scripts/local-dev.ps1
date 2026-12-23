# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.
#
# Local-only development stack: Redis, Firebase emulators, Django backend, Vite frontend.
# Uses NO production secrets or data. AI is mocked via AI_MOCK_MODE.
#
# Usage (from the repo root):
#   powershell -ExecutionPolicy Bypass -File scripts/local-dev.ps1
#   powershell -ExecutionPolicy Bypass -File scripts/local-dev.ps1 -Stop
#
# Prereqs: Docker (for Redis), Node, Java 21+ (Firebase emulators), Python deps installed.

param(
  [switch]$Stop
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$PidFile = Join-Path $Root '.local-dev-pids.json'

function Test-Port([int]$Port) {
  try { return [bool](Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop) }
  catch { return $false }
}

function Wait-Port([int]$Port, [int]$TimeoutSec = 90) {
  $deadline = (Get-Date).AddSeconds($TimeoutSec)
  while ((Get-Date) -lt $deadline) {
    if (Test-Port $Port) { return $true }
    Start-Sleep -Milliseconds 500
  }
  return $false
}

if ($Stop) {
  if (Test-Path $PidFile) {
    $pids = Get-Content $PidFile | ConvertFrom-Json
    foreach ($p in $pids) {
      try { Stop-Process -Id $p.pid -Force -ErrorAction Stop; Write-Host "Stopped $($p.name) ($($p.pid))" }
      catch { Write-Host "Already stopped: $($p.name)" }
    }
  }
  docker stop cs-redis 2>$null | Out-Null
  Remove-Item $PidFile -ErrorAction SilentlyContinue
  Write-Host 'Local stack stopped.'
  exit 0
}

$started = @()

# 1) Redis (Docker)
if (Test-Port 6379) {
  Write-Host 'Redis already running on 6379.'
} else {
  docker run -d --name cs-redis -p 6379:6379 redis:7-alpine | Out-Null
  if (-not (Wait-Port 6379 60)) { throw 'Redis did not start on 6379.' }
  Write-Host 'Redis started (Docker cs-redis).'
}

# 2) Firebase emulators (Firestore 8085, Database 9000, Auth 9099)
if (-not (Test-Port 8085)) {
  $emu = Start-Process powershell -PassThru -ArgumentList @(
    '-NoExit', '-Command',
    "Set-Location '$Root'; npx firebase-tools emulators:start --only firestore,database,auth --project demo-codesentinel"
  )
  $started += [pscustomobject]@{ name = 'emulators'; pid = $emu.Id }
  if (-not (Wait-Port 8085 120)) { Write-Warning 'Firestore emulator not up yet (check the emulator window).' }
  else { Write-Host 'Firebase emulators started.' }
} else {
  Write-Host 'Firebase emulators already running (8085).'
}

# 2b) Seed a local test user in the Auth emulator (email/password)
try {
  $seed = @{
    email = 'dev@local.test'; password = 'devpassword123'; returnSecureToken = $true
  } | ConvertTo-Json
  Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:9099/identitytoolkit.googleapis.com/v1/accounts:signUp?key=demo' `
    -ContentType 'application/json' -Body $seed | Out-Null
  Write-Host 'Seeded Auth emulator user dev@local.test.'
} catch {
  Write-Host 'Auth user already exists or emulator not ready (sign-in will create it on first use).'
}

# 3) Backend (Django) with AI mock mode and emulator-backed services
$backendEnv = @{
  DJANGO_SECRET_KEY       = 'local-dev-only-not-a-secret'
  DJANGO_DEBUG            = 'True'
  DJANGO_ALLOWED_HOSTS    = 'localhost,127.0.0.1'
  FIREBASE_PROJECT_ID     = 'demo-codesentinel'
  FIRESTORE_EMULATOR_HOST = '127.0.0.1:8085'
  FIREBASE_AUTH_EMULATOR_HOST = '127.0.0.1:9099'
  FIREBASE_DATABASE_EMULATOR_HOST = '127.0.0.1:9000'
  FIREBASE_RTDB_URL       = 'http://127.0.0.1:9000?ns=demo-codesentinel'
  REDIS_URL               = 'redis://127.0.0.1:6379/0'
  AI_MOCK_MODE            = '1'
  LOCAL_DEV_AUTH          = '1'
  LOCAL_FAKE_GITHUB       = '1'
  NVIDIA_API_KEY          = 'local-dummy'
  GEMINI_API_KEY          = 'local-dummy'
  GROQ_API_KEY            = 'local-dummy'
}
foreach ($k in $backendEnv.Keys) { Set-Item -Path "Env:$k" -Value $backendEnv[$k] }

if (-not (Test-Port 8000)) {
  $backendCmd = "Set-Location '$Root/backend'; $($backendEnv.GetEnumerator() | ForEach-Object { `$env:$($_.Key) = '$($_.Value)'; } -join ' '); python manage.py runserver 127.0.0.1:8000"
  $be = Start-Process powershell -PassThru -ArgumentList @('-NoExit', '-Command', $backendCmd)
  $started += [pscustomobject]@{ name = 'backend'; pid = $be.Id }
  if (-not (Wait-Port 8000 90)) { Write-Warning 'Backend not up yet (check the backend window).' }
  else { Write-Host 'Backend started on http://127.0.0.1:8000.' }
} else {
  Write-Host 'Backend already running on 8000.'
}

# 4) Frontend (Vite)
$frontendEnv = @{
  VITE_LOCAL_DEV_AUTH = 'true'
  VITE_API_BASE_URL = 'http://127.0.0.1:8000/api'
  VITE_FIREBASE_API_KEY = 'demo-api-key'
  VITE_FIREBASE_AUTH_DOMAIN = 'demo-codesentinel.firebaseapp.com'
  VITE_FIREBASE_PROJECT_ID = 'demo-codesentinel'
  VITE_FIREBASE_STORAGE_BUCKET = 'demo-codesentinel.appspot.com'
  VITE_FIREBASE_MESSAGING_SENDER_ID = '000000000000'
  VITE_FIREBASE_APP_ID = '1:000000000000:web:local'
  VITE_FIREBASE_RTDB_URL = 'http://127.0.0.1:9000?ns=demo-codesentinel'
}
if (-not (Test-Port 5173)) {
  $feCmd = "Set-Location '$Root/frontend'; $($frontendEnv.GetEnumerator() | ForEach-Object { `$env:$($_.Key) = '$($_.Value)'; } -join ' '); npm run dev"
  $fe = Start-Process powershell -PassThru -ArgumentList @('-NoExit', '-Command', $feCmd)
  $started += [pscustomobject]@{ name = 'frontend'; pid = $fe.Id }
  if (-not (Wait-Port 5173 90)) { Write-Warning 'Frontend not up yet (check the frontend window).' }
  else { Write-Host 'Frontend started on http://127.0.0.1:5173.' }
} else {
  Write-Host 'Frontend already running on 5173.'
}

if ($started.Count -gt 0) { $started | ConvertTo-Json | Set-Content $PidFile }
Write-Host ''
Write-Host 'Probe:'
Write-Host '  Redis   : docker exec cs-redis redis-cli ping'
Write-Host '  Backend : curl http://127.0.0.1:8000/api/health'
Write-Host '  Frontend: start http://127.0.0.1:5173'
Write-Host '  Emulator UI: http://127.0.0.1:4000'
Write-Host ''
Write-Host 'Quota pause control (while the stack runs):'
Write-Host '  cd backend; python manage.py ai_mock fail-after 5   # pause after 5 mock AI calls'
Write-Host '  cd backend; python manage.py ai_mock reset          # allow Continue'
Write-Host ''
Write-Host 'Stop with: powershell -ExecutionPolicy Bypass -File scripts/local-dev.ps1 -Stop'
