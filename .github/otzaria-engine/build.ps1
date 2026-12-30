$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

python (Join-Path $PSScriptRoot 'build_config.py') validate
$target = Get-Content (Join-Path $PSScriptRoot 'target.json') -Raw | ConvertFrom-Json
$manifest = Get-Content (Join-Path $PSScriptRoot 'native-patches.json') -Raw | ConvertFrom-Json
$source = $env:OTZARIA_FLUTTER_SOURCE
$arch = $env:OTZARIA_ARCH
$artifact = Join-Path $env:GITHUB_WORKSPACE 'engine-artifacts'
$engineSrc = Join-Path $source 'engine/src'
$skia = Join-Path $engineSrc 'flutter/third_party/skia'
$ninja = Join-Path $source 'third_party/ninja/ninja.exe'
$clangTools = Join-Path $engineSrc 'flutter/buildtools/windows-x64/clang/bin'
$readobj = Join-Path $clangTools 'llvm-readobj.exe'
$buildDir = if ($arch -eq 'x64') { 'out/host_release' } else { 'out/host_release_arm64' }
$outDir = Join-Path $engineSrc $buildDir
$engineArg = "--gn-args=engine_version=""$($target.engineRevision)"""

# Native patches are committed in GITHUB_SHA; only the external Skia checkout is patched here.
foreach ($patch in $manifest.skia) {
    $patchFile = Join-Path $PSScriptRoot $patch.file
    git -C $skia apply --check --whitespace=error $patchFile
    git -C $skia apply --whitespace=error $patchFile
}
git -C $skia diff --stat | Set-Content (Join-Path $artifact 'skia-diff-stat.txt')

$baselineUrl = "https://storage.googleapis.com/flutter_infra_release/flutter/$($target.engineArtifactRevision)/windows-$arch-release/windows-$arch-flutter.zip"
$baselinePath = Join-Path $env:OTZARIA_BUILD_ROOT "official-windows-$arch-flutter.zip"
$baselineDir = Join-Path $env:OTZARIA_BUILD_ROOT 'baseline'
Invoke-WebRequest $baselineUrl -OutFile $baselinePath
$baselineHash = (Get-FileHash $baselinePath).Hash.ToLowerInvariant()
Expand-Archive -LiteralPath $baselinePath -DestinationPath $baselineDir

function Read-Exports($dll) {
    $lines = & $readobj --file-headers --coff-exports $dll
    $machine = if ($arch -eq 'x64') { 'IMAGE_FILE_MACHINE_AMD64' } else { 'IMAGE_FILE_MACHINE_ARM64' }
    if (-not ($lines -match "Machine: $machine ")) { throw "Expected $machine in $dll" }
    $exports = @($lines | Where-Object { $_ -match '^  (Ordinal|Name): ' })
    if ($exports.Count -eq 0) { throw "No PE exports in $dll" }
    return $exports
}

$baselineExports = Read-Exports (Join-Path $baselineDir 'flutter_windows.dll')
$baselineExports | Set-Content (Join-Path $artifact 'baseline-exports.txt')
$clangVersion = & (Join-Path $clangTools 'clang-cl.exe') --version
$clangVersion | Set-Content (Join-Path $artifact 'clang-version.txt')

Push-Location $engineSrc
try {
    $testArg = if ($arch -eq 'x64') { '--enable-unittests' } else { '--no-enable-unittests' }
    python flutter/tools/gn --runtime-mode release --no-lto --no-goma --no-rbe "--windows-cpu=$arch" $testArg $engineArg 2>&1 |
        Tee-Object -FilePath (Join-Path $artifact 'configure.log')
    $argsGn = Join-Path $outDir 'args.gn'
    if ((Get-Content $argsGn -Raw) -notmatch ('(?m)^engine_version\s*=\s*"' + $target.engineRevision + '"\s*$')) {
        throw "The compatibility engine revision was not set in $argsGn"
    }
    Copy-Item $argsGn $artifact
    $hashMatch = [regex]::Match((Get-Content $argsGn -Raw), '(?m)^content_hash\s*=\s*"([a-f0-9]{40})"\s*$')
    if (-not $hashMatch.Success) { throw 'The compiled engine content_hash was not recorded in args.gn' }
    $compiledContentHash = $hashMatch.Groups[1].Value
    & $ninja -C $buildDir -j 3 flutter_windows 2>&1 | Tee-Object -FilePath (Join-Path $artifact 'complete-build.log')

    $dll = Join-Path $outDir 'flutter_windows.dll'
    $exports = Read-Exports $dll
    $exports | Set-Content (Join-Path $artifact 'complete-exports.txt')
    if (Compare-Object $baselineExports $exports -SyncWindow 0 -CaseSensitive) {
        throw 'The custom DLL changed official Windows PE export names or ordinals'
    }


    $dest = Join-Path $artifact 'complete'
    New-Item -ItemType Directory -Path $dest | Out-Null
    $debugDirectory = & $readobj --coff-debug-directory $dll
    $debugDirectory | Set-Content (Join-Path $dest 'debug-directory.txt')
    if (-not ($debugDirectory -match 'PDBGUID:')) { throw 'The custom DLL has no recorded PDB identity' }
    $files = foreach ($name in 'flutter_windows.dll', 'flutter_windows.dll.exp', 'flutter_windows.dll.lib', 'flutter_windows.dll.pdb') {
        $file = Join-Path $outDir $name
        if ((Get-Item $file).Length -eq 0) { throw "Empty build output: $name" }
        $file
    }
    $archive = Join-Path $dest "flutter_windows-windows-$arch-release.zip"
    Compress-Archive -LiteralPath $files -DestinationPath $archive -CompressionLevel Optimal
    $checksums = foreach ($file in @($archive) + $files) {
        "{0}  {1}" -f (Get-FileHash $file).Hash.ToLowerInvariant(), (Split-Path $file -Leaf)
    }
    $checksums | Set-Content (Join-Path $dest 'SHA256SUMS.txt')
    $patchHashes = [ordered]@{}
    foreach ($patch in @($manifest.flutter) + @($manifest.skia)) {
        $patchHashes[$patch.file] = (Get-FileHash (Join-Path $PSScriptRoot $patch.file)).Hash.ToLowerInvariant()
    }
    [ordered]@{
        schemaVersion = 1
        variant = 'complete'
        releaseIntent = 'test-only'
        architecture = $arch
        runtimeMode = 'release'
        flutterVersion = $target.flutterVersion
        sourceRepository = "https://github.com/$($target.repository)"
        sourceCommit = $env:GITHUB_SHA
        officialFrameworkRevision = $target.frameworkRevision
        officialEngineSourceRevision = $target.engineSourceRevision
        compatibilityEngineVersion = $target.engineRevision
        engineArtifactRevision = $target.engineArtifactRevision
        officialEngineContentHash = $target.engineContentHash
        compiledEngineContentHash = $compiledContentHash
        skiaCommit = $target.skiaRevision
        dartCommit = $target.dartRevision
        patchSha256 = $patchHashes
        nativePatchMode = 'baked-native-source'
        nativeUnitTests = $(if ($arch -eq 'x64') { 'pending' } else { 'not run; cross-compiled on x64' })
        runtimeValidation = 'required in the following native runner job'
        officialArchiveSha256 = $baselineHash
        officialArchiveUrl = $baselineUrl
        workflowCommit = $env:GITHUB_SHA
        workflowRun = "$env:GITHUB_SERVER_URL/$env:GITHUB_REPOSITORY/actions/runs/$env:GITHUB_RUN_ID"
        workflowRunAttempt = $env:GITHUB_RUN_ATTEMPT
        depotToolsCommit = $target.depotToolsRevision
        runnerImage = $env:ImageVersion
        visualCppVersion = $env:OTZARIA_MSVC_VERSION
        windowsSdkVersion = $env:OTZARIA_WINDOWS_SDK
        clangVersion = $clangVersion
    } | ConvertTo-Json -Depth 8 | Tee-Object -FilePath (Join-Path $dest 'provenance.json')
    if ($arch -eq 'x64') {
        foreach ($spec in $manifest.testTargets) {
            $suite = [IO.Path]::GetFileNameWithoutExtension($spec.binary)
            & $ninja -C $buildDir -j 3 $suite 2>&1 | Tee-Object -FilePath (Join-Path $artifact "$suite-build.log")
            $test = Join-Path $outDir "$suite.exe"
            $xml = Join-Path $artifact "$suite.xml"
            Push-Location $outDir
            try {
                & $test "--gtest_filter=$($spec.filter)" "--gtest_output=xml:$xml" 2>&1 |
                    Tee-Object -FilePath (Join-Path $artifact "$suite.log")
            }
            finally { Pop-Location }
        }
        python (Join-Path $PSScriptRoot 'build_config.py') verify-tests $artifact --output (Join-Path $artifact 'native-test-results.json')
    }

    if ($arch -eq 'x64') {
        $provenancePath = Join-Path $dest 'provenance.json'
        $provenance = Get-Content $provenancePath -Raw | ConvertFrom-Json
        $provenance.nativeUnitTests = 'passed; see native-test-results.json'
        $provenance | ConvertTo-Json -Depth 8 | Set-Content $provenancePath
    }
    python (Join-Path $PSScriptRoot 'build_config.py') verify-artifact $artifact $arch
    @(
        "### Flutter $($target.flutterVersion) custom test engine / $arch"
        ''
        '    ' + $checksums[0]
        ''
        '    ' + (($debugDirectory | Select-String 'PDBGUID') -join ' ').Trim()
        ''
        'Native runtime verification follows in a separate job. No release is published by this workflow.'
    ) >> $env:GITHUB_STEP_SUMMARY
}
finally { Pop-Location }
