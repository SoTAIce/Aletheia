# Client checks (docs/desktop_client_plan.md section 9): Go vet and tests, the frontend type check, and
# the safety rules of section 6. Needs bindings and node_modules (run build.ps1 once first).
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$failed = @()

function Invoke-Check([string]$name, [scriptblock]$step) {
    Write-Host "== $name"
    & $step
    if ($LASTEXITCODE -ne 0) { $script:failed += $name }
}

Invoke-Check 'go vet' { go vet ./... }
Invoke-Check 'go vet (probe)' { go vet -tags probe ./... }
Invoke-Check 'go test' { go test -count=1 ./... }
Push-Location frontend
try {
    Invoke-Check 'svelte-check' { npx svelte-check --tsconfig ./tsconfig.json --fail-on-warnings }
    Invoke-Check 'vitest' { npx vitest run }
} finally { Pop-Location }

# Section 6: only src/lib/markdown.ts may produce HTML; nothing stores data in the page or runs strings
# as code; nothing is loaded from outside (the SVG namespace name is not a resource).
Write-Host '== safety rules'
$sources = Get-ChildItem -Recurse -File frontend/src -Include *.ts, *.svelte, *.js, *.css
$sources += Get-Item frontend/index.html
foreach ($file in $sources) {
    $text = Get-Content -Raw -Encoding UTF8 $file.FullName
    $name = $file.FullName.Substring($PSScriptRoot.Length + 1)
    $rules = @('localStorage', 'sessionStorage', 'eval\(', 'new Function', 'document\.write', 'https?://(?!127\.0\.0\.1|www\.w3\.org/2000/svg)')
    if ($file.Name -ne 'markdown.ts') { $rules += @('innerHTML', 'outerHTML', 'insertAdjacentHTML', '\{@html') }
    foreach ($rule in $rules) {
        if ($text -match $rule) { Write-Host "  ${name}: $rule"; $failed += "safety: $name" }
    }
}

if ($failed.Count) { Write-Host ('FAILED: ' + ($failed -join ', ')); exit 1 }
Write-Host 'Client checks PASS'
