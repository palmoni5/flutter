$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

$infra = Split-Path $PSScriptRoot -Parent
$target = Get-Content (Join-Path $infra 'target.json') -Raw | ConvertFrom-Json
$arch = $env:OTZARIA_ARCH
$hostArch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString().ToLowerInvariant()
if ($arch -notin @('x64', 'arm64') -or $hostArch -ne $arch) {
    throw "Expected a native Windows $arch runner, found $hostArch"
}
$artifact = Join-Path $env:GITHUB_WORKSPACE 'paragraph-validation'
$buildArtifact = Join-Path $env:GITHUB_WORKSPACE 'engine-artifacts'
$root = Join-Path ([IO.Path]::GetPathRoot($env:GITHUB_WORKSPACE)) 'otz'
$probe = Join-Path $root 'paragraph_probe'
$sdk = Join-Path $root 'release-sdk'
New-Item -ItemType Directory -Path $artifact, $root | Out-Null

git clone --branch $target.flutterVersion --depth=1 https://github.com/flutter/flutter.git $sdk
if ((git -C $sdk rev-parse HEAD) -ne $target.frameworkRevision) { throw 'The official SDK framework revision differs' }
if ((Get-Content (Join-Path $sdk 'bin/internal/engine.version') -Raw).Trim() -ne $target.engineArtifactRevision) {
    throw 'The official SDK engine artifact pin differs'
}
$flutter = Join-Path $sdk 'bin/flutter.bat'
& $flutter --version 2>&1 | Tee-Object -FilePath (Join-Path $artifact 'flutter-bootstrap.log')
$versionText = (& $flutter --version --machine) -join "`n"
$jsonStart = $versionText.IndexOf('{')
if ($jsonStart -lt 0) { throw 'Flutter version JSON was missing' }
$versionJson = $versionText.Substring($jsonStart)
$version = $versionJson | ConvertFrom-Json
if ($version.frameworkVersion -ne $target.flutterVersion -or $version.frameworkRevision -ne $target.frameworkRevision -or
    $version.engineRevision -ne $target.engineRevision -or $version.engineContentHash -ne $target.engineContentHash) {
    throw 'The bootstrapped official SDK differs from the pinned framework or engine identities'
}
$versionJson | Set-Content (Join-Path $artifact 'flutter-version.json')

Push-Location $root
try {
    & $flutter create --empty --platforms=windows --project-name=paragraph_probe $probe 2>&1 |
        Tee-Object -FilePath (Join-Path $artifact 'app-create.log')
}
finally { Pop-Location }
Copy-Item (Join-Path $PSScriptRoot 'paragraph_style_lookup_probe.dart') (Join-Path $probe 'lib/main.dart') -Force
Copy-Item (Join-Path $PSScriptRoot 'keyboard_probe.dart') (Join-Path $probe 'lib/keyboard_probe.dart') -Force
Push-Location $probe
try {
    & $flutter analyze --no-pub 2>&1 | Tee-Object -FilePath (Join-Path $artifact 'app-analyze.log')
    & $flutter build windows --release "--dart-define=PROBE_SDK_VERSION=$($target.flutterVersion)" `
        "--dart-define=PROBE_ENGINE_REVISION=$($target.engineRevision)" "--dart-define=PROBE_BUILD_COMMIT=$env:GITHUB_SHA" `
        "--dart-define=PROBE_ARCH=$arch" 2>&1 | Tee-Object -FilePath (Join-Path $artifact 'app-build.log')
}
finally { Pop-Location }
Copy-Item (Join-Path $probe 'pubspec.yaml') (Join-Path $artifact 'probe-pubspec.yaml')
Copy-Item (Join-Path $probe 'pubspec.lock') (Join-Path $artifact 'probe-pubspec.lock')
$releaseDir = Join-Path $probe "build/windows/$arch/runner/Release"
$probeHash = (Get-FileHash (Join-Path $releaseDir 'data/app.so')).Hash.ToLowerInvariant()
$zipName = "flutter_windows-windows-$arch-release.zip"
$hashes = [ordered]@{ appSnapshotSha256 = $probeHash }

foreach ($variant in 'stock', 'complete') {
    $output = Join-Path $root "probe-$variant"
    Copy-Item $releaseDir -Destination $output -Recurse
    $dll = Join-Path $output 'flutter_windows.dll'
    if ($variant -eq 'complete') {
        $zip = Join-Path $buildArtifact "complete/$zipName"
        $expanded = Join-Path $root 'probe-engine-complete'
        Expand-Archive -LiteralPath $zip -DestinationPath $expanded
        Copy-Item (Join-Path $expanded 'flutter_windows.dll') -Destination $dll -Force
    }
    $hashes[$variant] = (Get-FileHash $dll).Hash.ToLowerInvariant()
    if ((Get-FileHash (Join-Path $output 'data/app.so')).Hash.ToLowerInvariant() -ne $probeHash) {
        throw 'The stock and complete runs must use the identical official AOT snapshot'
    }
}

for ($round = 1; $round -le 3; $round++) {
    $variants = if ($round % 2 -eq 1) { @('stock', 'complete') } else { @('complete', 'stock') }
    foreach ($variant in $variants) {
        $output = Join-Path $root "probe-$variant"
        $report = Join-Path $artifact "$variant-$round.json"
        $process = Start-Process (Join-Path $output 'paragraph_probe.exe') -WorkingDirectory $output -ArgumentList ('"{0}"' -f $report) -PassThru
        if (-not $process.WaitForExit(600000)) {
            $process.Kill()
            throw "Paragraph probe timed out: $variant / $round"
        }
        if ($process.ExitCode -ne 0 -or -not (Test-Path $report)) {
            throw "Paragraph probe failed: $variant / $round, exit code $($process.ExitCode)"
        }
    }
    python (Join-Path $PSScriptRoot 'compare_paragraph_style_lookup.py') (Join-Path $artifact "stock-$round.json") (Join-Path $artifact "complete-$round.json") 2>&1 |
        Tee-Object -FilePath (Join-Path $artifact "comparison-$round.json")
}
$hashes | ConvertTo-Json | Set-Content (Join-Path $artifact 'sha256.json')
[ordered]@{
    architecture = $arch
    nativeHostArchitecture = $hostArch
    flutterVersion = $target.flutterVersion
    frameworkRevision = $target.frameworkRevision
    engineRevision = $target.engineRevision
    sourceCommit = $env:GITHUB_SHA
    runsPerEngine = 3
    geometryComparison = 'passed'
    snapshotSha256 = $probeHash
    clipboardHistoryUi = 'not automated; interactive probe supplied for manual verification'
} | ConvertTo-Json | Set-Content (Join-Path $artifact 'runtime-results.json')

$manual = Join-Path $root 'probe-complete'
Copy-Item (Join-Path $buildArtifact 'complete/provenance.json') (Join-Path $manual 'engine-provenance.json')
$vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
$vs = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
$redistRoot = Join-Path $vs 'VC/Redist/MSVC'
$redist = Get-ChildItem $redistRoot -Directory | Where-Object { $_.Name -match '^\d+(\.\d+)+$' } | Sort-Object { [version]$_.Name } -Descending |
    ForEach-Object { Join-Path $_.FullName "$arch/Microsoft.VC143.CRT" } | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $redist) { throw "The native $arch Visual C++ runtime redistributables were not found" }
Copy-Item (Join-Path $redist '*.dll') $manual
@('@echo off', 'cd /d "%~dp0"', 'start "" paragraph_probe.exe --interactive') |
    Set-Content -Encoding ascii (Join-Path $manual 'Start-keyboard-probe.cmd')
$manualZip = Join-Path $artifact "otzaria-keyboard-probe-windows-$arch.zip"
Compress-Archive -Path (Join-Path $manual '*') -DestinationPath $manualZip -CompressionLevel Optimal
"{0}  {1}" -f (Get-FileHash $manualZip).Hash.ToLowerInvariant(), (Split-Path $manualZip -Leaf) |
    Set-Content (Join-Path $artifact 'MANUAL_PROBE_SHA256SUMS.txt')
"### Native $arch runtime: three stock/custom comparisons passed on the same official AOT snapshot." >> $env:GITHUB_STEP_SUMMARY
'The interactive keyboard probe requires a separate manual Win+V/Shift/numpad check.' >> $env:GITHUB_STEP_SUMMARY
