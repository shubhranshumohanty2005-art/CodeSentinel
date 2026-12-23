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

$EmuCorePorts = @(9099, 8085, 9000) # Auth, Firestore, Realtime Database
$EmuAuxPorts = @(4000, 4400, 4500, 9150) # Emulator UI, Hub, Logging, Firestore WS
$AllStackPorts = $EmuAuxPorts + $EmuCorePorts + @(8000, 5173)

function Test-Port([int]$Port, [int]$TimeoutMs = 400) {
  foreach ($addr in @('127.0.0.1', '::1')) {
    $client = $null
    try {
      $client = New-Object System.Net.Sockets.TcpClient
      $iar = $client.BeginConnect($addr, $Port, $null, $null)
      if ($iar.AsyncWaitHandle.WaitOne($TimeoutMs, $false) -and $client.Connected) {
        $client.EndConnect($iar)
        return $true
      }
    } catch {
      # Try next loopback address
    } finally {
      if ($client) { $client.Dispose() }
    }
  }
  return $false
}

function Test-HttpAlive([string]$Url, [int]$TimeoutSec = 3, [int[]]$OkStatuses = @(200)) {
  try {
    $resp = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec $TimeoutSec -ErrorAction Stop
    return ($OkStatuses -contains [int]$resp.StatusCode)
  } catch {
    $webResp = $_.Exception.Response
    if ($webResp -and $webResp.StatusCode) {
      return ($OkStatuses -contains [int]$webResp.StatusCode)
    }
    return $false
  }
}

function Wait-Until([scriptblock]$Condition, [int]$TimeoutSec, [string]$Label) {
  $deadline = (Get-Date).AddSeconds($TimeoutSec)
  while ((Get-Date) -lt $deadline) {
    if (& $Condition) { return $true }
    Start-Sleep -Milliseconds 500
  }
  Write-Warning "Timed out after ${TimeoutSec}s waiting for $Label."
  return $false
}

function Stop-ProcessTree([int]$ProcessId) {
  if ($ProcessId -le 0 -or $ProcessId -eq $PID) { return }
  try {
    & taskkill /PID $ProcessId /T /F 2>$null | Out-Null
  } catch {
    # Ignore already-exited processes
  }
}

function Get-ProjectStackProcesses {
  Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    $_.ProcessId -ne $PID -and
    $_.Name -ne 'agy.exe' -and
    $_.Name -ne 'com.docker.backend.exe' -and
    (
      ($_.CommandLine -match 'demo-codesentinel') -or
      ($_.CommandLine -match 'cloud-firestore-emulator') -or
      ($_.CommandLine -match 'firebase-database-emulator') -or
      ($_.CommandLine -match 'Set-Location ''[^'']*DevLog AI2') -or
      ($_.CommandLine -match 'CodeSentinel - (Emulators|Backend|Frontend)') -or
      ($_.Name -eq 'python.exe' -and $_.CommandLine -match 'manage\.py runserver 127\.0\.0\.1:8000') -or
      ($_.CommandLine -match ([regex]::Escape($Root) + '[\\/]frontend[\\/]node_modules'))
    )
  }
}

function Test-RedisPing {
  try {
    $out = (& docker exec cs-redis redis-cli ping 2>$null)
    return ($LASTEXITCODE -eq 0 -and ($out -join '').Trim() -eq 'PONG')
  } catch {
    return $false
  }
}

function Save-PidEntries([array]$Entries) {
  $byName = [ordered]@{}
  if (Test-Path $PidFile) {
    try {
      $existing = Get-Content $PidFile -Raw | ConvertFrom-Json
      foreach ($item in @($existing)) {
        if ($item -and $item.name -and $item.pid) {
          $proc = Get-Process -Id ([int]$item.pid) -ErrorAction SilentlyContinue
          if ($proc) { $byName[$item.name] = [int]$item.pid }
        }
      }
    } catch {
      # Overwrite corrupt pid file cleanly
    }
  }
  foreach ($entry in $Entries) {
    if ($entry -and $entry.name -and $entry.pid) {
      $byName[$entry.name] = [int]$entry.pid
    }
  }
  if ($byName.Count -gt 0) {
    $list = @()
    foreach ($k in $byName.Keys) {
      $list += [pscustomobject]@{ name = $k; pid = $byName[$k] }
    }
    $list | ConvertTo-Json | Set-Content -Path $PidFile -Encoding UTF8
  }
}

function Get-ListenerSummary([int[]]$Ports) {
  $found = @()
  foreach ($port in $Ports) {
    $conns = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
      Where-Object { $_.OwningProcess -gt 0 }
    if ($conns) {
      foreach ($c in $conns) {
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$($c.OwningProcess)" -ErrorAction SilentlyContinue
        $name = if ($p) { $p.Name } else { 'unknown' }
        $found += "${port} (PID $($c.OwningProcess), $name)"
      }
    } elseif (Test-Port $port) {
      $found += "${port} (listening)"
    }
  }
  return ($found | Select-Object -Unique)
}

if ($Stop) {
  if (Test-Path $PidFile) {
    try {
      $saved = Get-Content $PidFile -Raw | ConvertFrom-Json
      foreach ($p in @($saved)) {
        if ($p -and $p.pid) {
          Stop-ProcessTree ([int]$p.pid)
          Write-Host "Stopped $($p.name) tree ($($p.pid))"
        }
      }
    } catch {
      Write-Warning "Could not parse $PidFile; falling back to project process scan."
    }
  }

  # Also clean up any orphaned child/duplicate processes belonging to this stack.
  $orphans = @(Get-ProjectStackProcesses)
  foreach ($proc in $orphans) {
    Stop-ProcessTree ([int]$proc.ProcessId)
    Write-Host "Stopped project process $($proc.Name) ($($proc.ProcessId))"
  }

  $prevEap = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    & docker stop cs-backend 2>$null | Out-Null
    & docker rm -f cs-backend 2>$null | Out-Null
    & docker stop cs-redis 2>$null | Out-Null
  } finally {
    $ErrorActionPreference = $prevEap
  }
  Remove-Item $PidFile -ErrorAction SilentlyContinue

  # Give Windows a brief moment to release torn-down loopback sockets.
  $remaining = @()
  for ($i = 0; $i -lt 6; $i++) {
    Start-Sleep -Milliseconds 500
    $remaining = @(Get-ListenerSummary $AllStackPorts)
    if ($remaining.Count -eq 0) { break }
  }
  if ($remaining.Count -gt 0) {
    Write-Warning "Some ports are still listening after -Stop: $($remaining -join ', ')"
    exit 1
  }
  Write-Host 'Local stack stopped (all target ports clear).'
  exit 0
}

$started = @()

# 1) Redis (Docker)
if ((Test-Port 6379) -and (Test-RedisPing)) {
  Write-Host 'Redis already running and healthy on 6379.'
} elseif (Test-Port 6379) {
  throw 'Port 6379 is already in use, but cs-redis did not respond PONG to redis-cli ping.'
} else {
  $existingContainer = (& docker ps -a --filter 'name=^/cs-redis$' --format '{{.Names}}' 2>$null)
  if ($existingContainer -and ($existingContainer -join '').Trim() -eq 'cs-redis') {
    & docker start cs-redis | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Failed to start existing Docker container cs-redis.' }
  } else {
    & docker run -d --name cs-redis -p 6379:6379 redis:7-alpine | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Failed to create Docker container cs-redis.' }
  }
  if (-not (Wait-Until { (Test-Port 6379) -and (Test-RedisPing) } 60 'Redis (6379 PONG)')) {
    throw 'Redis did not become healthy on port 6379 (PONG not received).'
  }
  Write-Host 'Redis started and healthy (Docker cs-redis on 6379).'
}

# 2) Firebase emulators (Auth 9099, Firestore 8085, Database 9000)
$openCore = @($EmuCorePorts | Where-Object { Test-Port $_ })
$closedCore = @($EmuCorePorts | Where-Object { -not (Test-Port $_) })
$openAux = @($EmuAuxPorts | Where-Object { Test-Port $_ })

if ($openCore.Count -eq $EmuCorePorts.Count) {
  Write-Host "Firebase emulators already running (ports $($EmuCorePorts -join ', '))."
} elseif ($openCore.Count -gt 0 -or $openAux.Count -gt 0) {
  $occupied = @(Get-ListenerSummary ($EmuCorePorts + $EmuAuxPorts))
  $msg = @(
    'Partial or stale Firebase emulator state detected; refusing to start a second copy.',
    "  Open core ports   : $($openCore -join ', ')",
    "  Missing core ports: $($closedCore -join ', ')",
    "  Occupied listeners: $($occupied -join ', ')",
    'Run: powershell -ExecutionPolicy Bypass -File scripts/local-dev.ps1 -Stop'
  ) -join [Environment]::NewLine
  throw $msg
} else {
  $firebaseCmd = Get-Command firebase -ErrorAction SilentlyContinue
  $emuRunner = if ($firebaseCmd) {
    'firebase emulators:start --only firestore,database,auth --project demo-codesentinel'
  } else {
    'npx --yes firebase-tools emulators:start --only firestore,database,auth --project demo-codesentinel'
  }
  $emuScript = "`$Host.UI.RawUI.WindowTitle = 'CodeSentinel - Emulators'; Set-Location '$Root'; $emuRunner"
  $emu = Start-Process powershell -PassThru -ArgumentList @('-NoExit', '-Command', $emuScript)
  $started += [pscustomobject]@{ name = 'emulators'; pid = $emu.Id }

  $emuReady = Wait-Until {
    if ($emu.HasExited) { return $true }
    (Test-Port 9099) -and (Test-Port 8085) -and (Test-Port 9000)
  } 120 'Firebase emulators (9099, 8085, 9000)'

  if ($emu.HasExited) {
    Save-PidEntries $started
    throw "Firebase emulator process exited early (exit code $($emu.ExitCode)). Check the emulator window."
  }
  if (-not $emuReady) {
    $stillMissing = @($EmuCorePorts | Where-Object { -not (Test-Port $_) })
    Save-PidEntries $started
    throw "Firebase emulators failed to open all ports (missing: $($stillMissing -join ', '))."
  }
  Write-Host 'Firebase emulators started (9099, 8085, 9000 listening).'
}

# Verify all three emulators answer HTTP
$emuHttpChecks = @(
  @{ Name = 'Auth emulator (9099)'; Url = 'http://127.0.0.1:9099/'; Codes = @(200, 404) },
  @{ Name = 'Firestore emulator (8085)'; Url = 'http://127.0.0.1:8085/'; Codes = @(200) },
  @{ Name = 'Database emulator (9000)'; Url = 'http://127.0.0.1:9000/.json?ns=demo-codesentinel'; Codes = @(200, 401, 403) }
)
foreach ($chk in $emuHttpChecks) {
  $ok = Wait-Until { Test-HttpAlive $chk.Url 3 $chk.Codes } 30 $chk.Name
  if (-not $ok) {
    Save-PidEntries $started
    throw "$($chk.Name) is listening but did not respond healthy at $($chk.Url)."
  }
}
Write-Host 'All three Firebase emulators verified healthy (9099, 8085, 9000).'

# 2b) Seed a local test user in the Auth emulator (email/password)
try {
  $seed = @{
    email = 'dev@local.test'; password = 'devpassword123'; returnSecureToken = $true
  } | ConvertTo-Json
  Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:9099/identitytoolkit.googleapis.com/v1/accounts:signUp?key=demo' `
    -ContentType 'application/json' -Body $seed -TimeoutSec 10 | Out-Null
  Write-Host 'Seeded Auth emulator user dev@local.test.'
} catch {
  $errBody = ''
  if ($_.ErrorDetails -and $_.ErrorDetails.Message) { $errBody = $_.ErrorDetails.Message }
  if ($errBody -match 'EMAIL_EXISTS') {
    Write-Host 'Auth emulator user dev@local.test already exists.'
  } else {
    Write-Warning "Auth user seed returned an unexpected error: $($_.Exception.Message)"
  }
}

# 3) Backend (Django) with AI mock mode and emulator-backed services
$VenvPython = Join-Path $Root 'backend\.venv\Scripts\python.exe'
if (-not (Test-Path $VenvPython)) {
  $msg = @(
    "Project virtualenv not found at $VenvPython.",
    'Create it and install dependencies:',
    '  py -3.11 -m venv backend\.venv',
    '  backend\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt'
  ) -join [Environment]::NewLine
  throw $msg
}

& $VenvPython -c "import django, rest_framework, firebase_admin, redis, requests, cryptography" 2>$null
if ($LASTEXITCODE -ne 0) {
  $msg = @(
    "Required backend dependencies are missing in $VenvPython.",
    'Install them with:',
    '  backend\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt'
  ) -join [Environment]::NewLine
  throw $msg
}

$backendEnv = @{
  DJANGO_SECRET_KEY               = 'local-dev-only-not-a-secret'
  DJANGO_DEBUG                    = 'True'
  DJANGO_ALLOWED_HOSTS            = 'localhost,127.0.0.1'
  FIREBASE_PROJECT_ID             = 'demo-codesentinel'
  FIREBASE_ADMIN_SDK_JSON_PATH    = ' '
  FIREBASE_ADMIN_SDK_JSON         = ' '
  FIRESTORE_EMULATOR_HOST         = '127.0.0.1:8085'
  FIREBASE_AUTH_EMULATOR_HOST     = '127.0.0.1:9099'
  FIREBASE_DATABASE_EMULATOR_HOST = '127.0.0.1:9000'
  FIREBASE_RTDB_URL               = 'http://127.0.0.1:9000?ns=demo-codesentinel'
  REDIS_URL                       = 'redis://127.0.0.1:6379/0'
  AI_MOCK_MODE                    = '1'
  LOCAL_DEV_AUTH                  = '1'
  LOCAL_FAKE_GITHUB               = '1'
  NVIDIA_API_KEY                  = 'local-dummy'
  GEMINI_API_KEY                  = 'local-dummy'
  GROQ_API_KEY                    = 'local-dummy'
}
foreach ($k in $backendEnv.Keys) { Set-Item -Path "Env:$k" -Value $backendEnv[$k] }

if (Test-Port 8000) {
  if (-not (Test-HttpAlive 'http://127.0.0.1:8000/api/health' 5 @(200))) {
    Save-PidEntries $started
    throw 'Port 8000 is already in use, but GET /api/health did not return HTTP 200.'
  }
  Write-Host 'Backend already running and healthy on http://127.0.0.1:8000.'
} else {
  $prevEap = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try { & $VenvPython -c "from google.cloud import firestore" 2>$null } finally { $ErrorActionPreference = $prevEap }
  $canUseHostFirestore = ($LASTEXITCODE -eq 0)

  if ($canUseHostFirestore) {
    $backendCmd = "`$Host.UI.RawUI.WindowTitle = 'CodeSentinel - Backend'; Set-Location '$Root/backend'; & '$VenvPython' manage.py runserver 127.0.0.1:8000"
    $be = Start-Process powershell -PassThru -ArgumentList @('-NoExit', '-Command', $backendCmd)
    $started += [pscustomobject]@{ name = 'backend'; pid = $be.Id }

    $beReady = Wait-Until {
      if ($be.HasExited) { return $true }
      (Test-Port 8000) -and (Test-HttpAlive 'http://127.0.0.1:8000/api/health' 3 @(200))
    } 90 'Backend (GET /api/health)'

    if ($be.HasExited) {
      Save-PidEntries $started
      throw "Backend process exited early (exit code $($be.ExitCode)). Check the backend window."
    }
    if (-not $beReady) {
      Save-PidEntries $started
      throw 'Backend did not become healthy at http://127.0.0.1:8000/api/health.'
    }
    Write-Host 'Backend started (backend\.venv) and healthy on http://127.0.0.1:8000.'
  } else {
    $dockerImg = (& docker images -q devlogai2-backend:latest 2>$null)
    if (-not $dockerImg) {
      Save-PidEntries $started
      throw 'Windows blocked grpcio (cygrpc) in backend\.venv and Docker image devlogai2-backend:latest was not found. Build it with: docker compose build backend'
    }
    Write-Host 'Note: Windows Application Control blocked grpcio in backend\.venv; running backend in Docker (cs-backend) with live mount.'
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & docker rm -f cs-backend 2>$null | Out-Null } finally { $ErrorActionPreference = $prevEap }
    & docker run -d --name cs-backend `
      --add-host=host.docker.internal:host-gateway `
      -p 127.0.0.1:8000:8000 `
      -v "$($Root)/backend:/app" `
      -e DJANGO_SECRET_KEY='local-dev-only-not-a-secret' `
      -e DJANGO_DEBUG='True' `
      -e DJANGO_ALLOWED_HOSTS='localhost,127.0.0.1' `
      -e FIREBASE_PROJECT_ID='demo-codesentinel' `
      -e FIREBASE_ADMIN_SDK_JSON_PATH=' ' `
      -e FIREBASE_ADMIN_SDK_JSON=' ' `
      -e FIRESTORE_EMULATOR_HOST='host.docker.internal:8085' `
      -e FIREBASE_AUTH_EMULATOR_HOST='host.docker.internal:9099' `
      -e FIREBASE_DATABASE_EMULATOR_HOST='host.docker.internal:9000' `
      -e FIREBASE_RTDB_URL='http://host.docker.internal:9000?ns=demo-codesentinel' `
      -e REDIS_URL='redis://host.docker.internal:6379/0' `
      -e AI_MOCK_MODE='1' `
      -e LOCAL_DEV_AUTH='1' `
      -e LOCAL_FAKE_GITHUB='1' `
      -e NVIDIA_API_KEY='local-dummy' `
      -e GEMINI_API_KEY='local-dummy' `
      -e GROQ_API_KEY='local-dummy' `
      devlogai2-backend:latest `
      gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 8 --timeout 90 --reload codesentinel.wsgi:application | Out-Null
    if ($LASTEXITCODE -ne 0) {
      Save-PidEntries $started
      throw 'Failed to start Docker container cs-backend.'
    }
    $beReady = Wait-Until {
      (Test-Port 8000) -and (Test-HttpAlive 'http://127.0.0.1:8000/api/health' 3 @(200))
    } 90 'Backend Docker (GET /api/health)'
    if (-not $beReady) {
      Save-PidEntries $started
      throw 'Docker backend cs-backend did not become healthy at http://127.0.0.1:8000/api/health.'
    }
    Write-Host 'Backend started (Docker cs-backend) and healthy on http://127.0.0.1:8000.'
  }
}

# 4) Frontend (Vite)
$frontendEnv = @{
  VITE_LOCAL_DEV_AUTH                = 'true'
  VITE_API_BASE_URL                  = 'http://127.0.0.1:8000/api'
  VITE_FIREBASE_API_KEY              = 'demo-api-key'
  VITE_FIREBASE_AUTH_DOMAIN          = 'demo-codesentinel.firebaseapp.com'
  VITE_FIREBASE_PROJECT_ID           = 'demo-codesentinel'
  VITE_FIREBASE_STORAGE_BUCKET       = 'demo-codesentinel.appspot.com'
  VITE_FIREBASE_MESSAGING_SENDER_ID  = '000000000000'
  VITE_FIREBASE_APP_ID               = '1:000000000000:web:local'
  VITE_FIREBASE_RTDB_URL             = 'http://127.0.0.1:9000?ns=demo-codesentinel'
}
foreach ($k in $frontendEnv.Keys) { Set-Item -Path "Env:$k" -Value $frontendEnv[$k] }

if (Test-Port 5173) {
  if (-not (Test-HttpAlive 'http://127.0.0.1:5173/' 5 @(200))) {
    Save-PidEntries $started
    throw 'Port 5173 is already in use, but http://127.0.0.1:5173/ did not return HTTP 200.'
  }
  Write-Host 'Frontend already running and healthy on http://127.0.0.1:5173.'
} else {
  $feCmd = "`$Host.UI.RawUI.WindowTitle = 'CodeSentinel - Frontend'; Set-Location '$Root/frontend'; npm run dev"
  $fe = Start-Process powershell -PassThru -ArgumentList @('-NoExit', '-Command', $feCmd)
  $started += [pscustomobject]@{ name = 'frontend'; pid = $fe.Id }

  $feReady = Wait-Until {
    if ($fe.HasExited) { return $true }
    (Test-Port 5173) -and (Test-HttpAlive 'http://127.0.0.1:5173/' 3 @(200))
  } 90 'Frontend (http://127.0.0.1:5173/)'

  if ($fe.HasExited) {
    Save-PidEntries $started
    throw "Frontend process exited early (exit code $($fe.ExitCode)). Check the frontend window."
  }
  if (-not $feReady) {
    Save-PidEntries $started
    throw 'Frontend did not become healthy at http://127.0.0.1:5173/.'
  }
  Write-Host 'Frontend started and healthy on http://127.0.0.1:5173.'
}

Save-PidEntries $started

Write-Host ''
Write-Host 'Local stack is healthy:'
Write-Host '  Redis       : 127.0.0.1:6379 (docker exec cs-redis redis-cli ping)'
Write-Host '  Auth Emu    : http://127.0.0.1:9099'
Write-Host '  Firestore   : http://127.0.0.1:8085'
Write-Host '  Database    : http://127.0.0.1:9000'
Write-Host '  Emulator UI : http://127.0.0.1:4000'
Write-Host '  Backend     : http://127.0.0.1:8000/api/health'
Write-Host '  Frontend    : http://127.0.0.1:5173'
Write-Host ''
Write-Host 'Quota pause control (while the stack runs):'
Write-Host '  backend\.venv\Scripts\python.exe backend\manage.py ai_mock fail-after 5   # pause after 5 mock AI calls'
Write-Host '  backend\.venv\Scripts\python.exe backend\manage.py ai_mock reset          # allow Continue'
Write-Host ''
Write-Host 'Stop with: powershell -ExecutionPolicy Bypass -File scripts/local-dev.ps1 -Stop'
