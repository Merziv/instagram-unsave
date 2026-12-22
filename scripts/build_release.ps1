Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot
try {
    $PytestExe = Join-Path $RepoRoot ".venv\Scripts\pytest.exe"
    $PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    $PyInstallerExe = Join-Path $RepoRoot ".venv\Scripts\pyinstaller.exe"
    $SpecPath = Join-Path $RepoRoot "InstagramUnsave.spec"
    $ExePath = Join-Path $RepoRoot "dist\InstagramUnsave.exe"
    $SumsPath = Join-Path $RepoRoot "dist\SHA256SUMS.txt"

    foreach ($tool in @($PytestExe, $PythonExe, $PyInstallerExe)) {
        if (-not (Test-Path -LiteralPath $tool)) {
            throw "Required build tool not found: $tool. Run 'uv pip install -e "".[dev,build]"" -c constraints.txt' first."
        }
    }

    Write-Host "[1/6] Running backend test suite (pytest)..."
    & $PytestExe -v
    if ($LASTEXITCODE -ne 0) {
        throw "Backend tests failed with exit code $LASTEXITCODE."
    }

    Write-Host "[2/6] Running frontend test suite (Vitest)..."
    & npm --prefix frontend test
    if ($LASTEXITCODE -ne 0) {
        throw "Frontend tests failed with exit code $LASTEXITCODE."
    }

    Write-Host "[3/6] Building frontend production bundle (Vite)..."
    & npm --prefix frontend run build
    if ($LASTEXITCODE -ne 0) {
        throw "Frontend production build failed with exit code $LASTEXITCODE."
    }

    Write-Host "[4/6] Building single-file executable (PyInstaller)..."
    & $PyInstallerExe --clean --noconfirm $SpecPath
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller build failed with exit code $LASTEXITCODE."
    }
    if (-not (Test-Path -LiteralPath $ExePath)) {
        throw "Expected executable was not produced at $ExePath."
    }

    Write-Host "[5/6] Running frozen executable smoke check (--smoke-check)..."
    $SmokeOut = [System.IO.Path]::GetTempFileName()
    $SmokeErr = [System.IO.Path]::GetTempFileName()
    try {
        $SmokeProc = Start-Process -FilePath $ExePath `
            -ArgumentList "--smoke-check" `
            -Wait `
            -PassThru `
            -RedirectStandardOutput $SmokeOut `
            -RedirectStandardError $SmokeErr
        $SmokeExit = $SmokeProc.ExitCode
        $OutText = Get-Content -LiteralPath $SmokeOut -Raw -ErrorAction SilentlyContinue
        $ErrText = Get-Content -LiteralPath $SmokeErr -Raw -ErrorAction SilentlyContinue
        if ($OutText) {
            Write-Host $OutText.TrimEnd()
        }
        if ($ErrText) {
            Write-Host $ErrText.TrimEnd()
        }
        if ($SmokeExit -ne 0) {
            throw "Frozen executable --smoke-check failed with exit code $SmokeExit."
        }
    } finally {
        Remove-Item -LiteralPath $SmokeOut, $SmokeErr -Force -ErrorAction SilentlyContinue
    }

    Write-Host "[6/6] Generating and verifying dist\SHA256SUMS.txt..."
    $Hash = (Get-FileHash -LiteralPath $ExePath -Algorithm SHA256).Hash.ToLowerInvariant()
    $SumsContent = "$Hash  InstagramUnsave.exe`n"
    [System.IO.File]::WriteAllText(
        $SumsPath,
        $SumsContent,
        (New-Object System.Text.UTF8Encoding($false))
    )

    & $PythonExe -c "import sys; from pathlib import Path; from backend.app.updater import parse_sha256sums; text = Path(sys.argv[1]).read_text(encoding='utf-8'); parsed = parse_sha256sums(text, 'InstagramUnsave.exe'); (sys.exit(f'Checksum parse mismatch: {parsed!r} != {sys.argv[2]!r}') if parsed != sys.argv[2] else print('Verified SHA256SUMS.txt via parse_sha256sums:', parsed))" $SumsPath $Hash
    if ($LASTEXITCODE -ne 0) {
        throw "SHA256SUMS.txt verification via parse_sha256sums failed with exit code $LASTEXITCODE."
    }

    $FileInfo = Get-Item -LiteralPath $ExePath
    $SizeMb = ($FileInfo.Length / 1MB).ToString("F2", [System.Globalization.CultureInfo]::InvariantCulture)
    Write-Host "Release build complete: $ExePath ($SizeMb MB, SHA-256: $Hash)"
} finally {
    Pop-Location
}
