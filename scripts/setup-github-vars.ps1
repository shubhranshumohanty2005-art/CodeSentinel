[CmdletBinding()]
param(
    [string]$EnvFile = ".env.deploy",
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $EnvFile)) {
    Write-Error "Missing '$EnvFile'. Copy '.env.deploy.example' to '$EnvFile' and fill in your values first."
    exit 1
}

if (-not (Get-Command gh -ErrorAction SilentlyContinue)) {
    Write-Error "GitHub CLI ('gh') not found in PATH."
    exit 1
}

$requiredKeys = @(
    "GCP_PROJECT_ID",
    "GCP_WIF_PROVIDER",
    "GCP_WIF_SERVICE_ACCOUNT",
    "FIREBASE_PROJECT_ID",
    "FIREBASE_RTDB_URL"
)
$optionalKeys = @(
    "BACKEND_HEALTH_URL",
    "MIN_INSTANCES_ENABLED"
)
$allowedKeys = $requiredKeys + $optionalKeys
$placeholderHints = @("your-gcp-project-id", "123456789012", "your-firebase-project-id", "xxxxxxxxxx")

$vars = @{}
foreach ($rawLine in Get-Content -LiteralPath $EnvFile -Encoding UTF8) {
    $line = $rawLine.Trim()
    if (-not $line -or $line.StartsWith("#")) { continue }
    $idx = $line.IndexOf("=")
    if ($idx -lt 1) {
        Write-Warning "Skipping malformed line in ${EnvFile}: $line"
        continue
    }
    $key = $line.Substring(0, $idx).Trim()
    $val = $line.Substring($idx + 1).Trim()
    if (($val.StartsWith('"') -and $val.EndsWith('"')) -or ($val.StartsWith("'") -and $val.EndsWith("'"))) {
        $val = $val.Substring(1, $val.Length - 2)
    }
    if ($allowedKeys -notcontains $key) {
        Write-Warning "Ignoring unknown variable '$key' (only workflow repository variables are allowed; put API keys in GCP Secret Manager)."
        continue
    }
    $vars[$key] = $val
}

$missing = @()
foreach ($req in $requiredKeys) {
    if (-not $vars.ContainsKey($req) -or [string]::IsNullOrWhiteSpace($vars[$req])) {
        $missing += $req
        continue
    }
    foreach ($hint in $placeholderHints) {
        if ($vars[$req].Contains($hint)) {
            Write-Error "Variable '$req' still contains example placeholder text ('$hint'). Update '$EnvFile' with real values."
            exit 1
        }
    }
}

if ($missing.Count -gt 0) {
    Write-Error ("Missing required variables in {0}: {1}" -f $EnvFile, ($missing -join ", "))
    exit 1
}

foreach ($key in $allowedKeys) {
    if (-not $vars.ContainsKey($key) -or [string]::IsNullOrWhiteSpace($vars[$key])) {
        continue
    }
    $val = $vars[$key]
    if ($DryRun) {
        Write-Host "[dry-run] gh variable set $key --body <set>"
    } else {
        gh variable set $key --body $val
        if ($LASTEXITCODE -ne 0) {
            Write-Error "Failed to set GitHub repository variable '$key'."
            exit $LASTEXITCODE
        }
        Write-Host "Set repository variable: $key"
    }
}

Write-Host ""
Write-Host "Current repository variables:"
if (-not $DryRun) {
    gh variable list
}
