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
$engineProvenance = Get-Content (Join-Path $buildArtifact 'complete/provenance.json') -Raw | ConvertFrom-Json
$buildCommit = $engineProvenance.sourceCommit
if ($buildCommit -notmatch '^[a-f0-9]{40}$' -or
    ($env:OTZARIA_ENGINE_BUILD_SHA -and $buildCommit -ne $env:OTZARIA_ENGINE_BUILD_SHA)) {
    throw 'The runtime engine source differs from the requested original build commit'
}
$diagnostic = $null
if ($env:OTZARIA_DIAGNOSTIC_REPORT) {
    $diagnostic = Get-Content $env:OTZARIA_DIAGNOSTIC_REPORT -Raw | ConvertFrom-Json
    if ($diagnostic.integrityVerified -ne $true -or $diagnostic.diagnosticOnly -ne $true -or
        $diagnostic.releaseApproval -ne $false -or $diagnostic.sourceCommit -ne $buildCommit -or
        $diagnostic.architecture -ne $arch) {
        throw 'The diagnostic artifact report is missing, mismatched or incorrectly approved'
    }
}
$root = Join-Path ([IO.Path]::GetPathRoot($env:GITHUB_WORKSPACE)) 'otz'
$probe = Join-Path $root 'paragraph_probe'
$sdk = Join-Path $root 'release-sdk'
New-Item -ItemType Directory -Path $artifact, $root -Force | Out-Null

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
Copy-Item (Join-Path $PSScriptRoot 'image_upload_probe.dart') (Join-Path $probe 'lib/image_upload_probe.dart') -Force
Push-Location $probe
try {
    & $flutter analyze --no-pub 2>&1 | Tee-Object -FilePath (Join-Path $artifact 'app-analyze.log')
    & $flutter build windows --release "--dart-define=PROBE_SDK_VERSION=$($target.flutterVersion)" `
        "--dart-define=PROBE_ENGINE_REVISION=$($target.engineRevision)" "--dart-define=PROBE_BUILD_COMMIT=$buildCommit" `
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

$hashes | ConvertTo-Json | Set-Content (Join-Path $artifact 'sha256.json')
try {
    @(Get-CimInstance Win32_VideoController | Select-Object Name, DriverVersion, DriverDate, VideoProcessor, PNPDeviceID, AdapterCompatibility) |
        ConvertTo-Json -Depth 5 | Set-Content (Join-Path $artifact 'video-controllers.json')
}
catch {
    @{ error = $_.Exception.Message } | ConvertTo-Json | Set-Content (Join-Path $artifact 'video-controllers.json')
}

# Finish all six image trials before geometry comparisons. A stock crash or
# timeout is recorded by the collector and cannot hide the custom engine runs.
# Defer the custom-failure gate until evidence and the manual probe are packaged.
$PSNativeCommandUseErrorActionPreference = $false
try {
    python (Join-Path $PSScriptRoot 'run_image_stress.py') --root $root --output $artifact --arch $arch `
        --engine-revision $target.engineRevision --build-sha $buildCommit
    $imageStressExitCode = $LASTEXITCODE
}
finally { $PSNativeCommandUseErrorActionPreference = $true }
$imageStress = Get-Content (Join-Path $artifact 'image-stress-results.json') -Raw | ConvertFrom-Json
if ($imageStressExitCode -notin @(0, 1) -or $imageStress.trials.Count -ne 6) {
    throw 'The image stress collector did not complete all six diagnostic trials'
}
$runtimeResults = [ordered]@{
    architecture = $arch
    nativeHostArchitecture = $hostArch
    flutterVersion = $target.flutterVersion
    frameworkRevision = $target.frameworkRevision
    engineRevision = $target.engineRevision
    sourceCommit = $buildCommit
    workflowCommit = $env:GITHUB_SHA
    diagnosticOnly = ($null -ne $diagnostic)
    releaseApproval = $false
    nativeUnitTests = $engineProvenance.nativeUnitTests
    runsPerEngine = 3
    geometryComparison = 'not completed'
    snapshotSha256 = $probeHash
    imageStress = $imageStress
    clipboardHistoryUi = 'not automated; interactive probe supplied for manual verification'
}
$runtimeResults | ConvertTo-Json -Depth 15 | Set-Content (Join-Path $artifact 'runtime-results.json')
$geometryFailure = $null
try {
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
    $runtimeResults.geometryComparison = 'passed'
}
catch {
    $geometryFailure = $_.Exception.Message
    $runtimeResults.geometryComparison = 'failed'
    $runtimeResults.geometryError = $geometryFailure
}
$runtimeResults | ConvertTo-Json -Depth 15 | Set-Content (Join-Path $artifact 'runtime-results.json')

$manual = Join-Path $root 'probe-complete'
Copy-Item (Join-Path $buildArtifact 'complete/provenance.json') (Join-Path $manual 'engine-provenance.json')
if ($null -ne $diagnostic) {
    Copy-Item $env:OTZARIA_DIAGNOSTIC_REPORT (Join-Path $manual 'engine-diagnostic-report.json')
    @(
        'DIAGNOSTIC BUILD ONLY - NOT APPROVED FOR RELEASE'
        'Native test failures or missing suites have not been waived.'
        'See engine-diagnostic-report.json for the exact native test status.'
        'The interactive probe requires manual Win+V, Shift and numpad verification.'
    ) | Set-Content -Encoding utf8 (Join-Path $manual 'DIAGNOSTIC-NOT-FOR-RELEASE.txt')
}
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
"### Native $arch diagnostic runtime" >> $env:GITHUB_STEP_SUMMARY
"Image stress: custom all three passed = $($imageStress.customAllPassed); stock all three passed = $($imageStress.stockAllPassed). Each trial records its process status, stdout/stderr and measured frame/decode counts." >> $env:GITHUB_STEP_SUMMARY
"Geometry comparison: $($runtimeResults.geometryComparison). Both variants used the identical official AOT snapshot." >> $env:GITHUB_STEP_SUMMARY
'A stock failure alone is not a D3D diagnosis. Runner video-controller information is recorded separately.' >> $env:GITHUB_STEP_SUMMARY
'The interactive keyboard probe requires a separate manual Win+V/Shift/numpad check.' >> $env:GITHUB_STEP_SUMMARY
if ($null -ne $diagnostic) {
    'Diagnostic run only: releaseApproval=false. Native test failures and missing suites remain recorded in diagnostic-artifact.json.' >> $env:GITHUB_STEP_SUMMARY
}
if ($geometryFailure) { throw $geometryFailure }
if ($imageStressExitCode -ne 0 -or $imageStress.customAllPassed -ne $true) {
    throw 'The custom engine did not pass all three image decode/render stress trials; diagnostic evidence was preserved'
}
