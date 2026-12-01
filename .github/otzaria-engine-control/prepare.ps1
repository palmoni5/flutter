$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$artifact = Join-Path $env:GITHUB_WORKSPACE 'engine-control-artifacts'
New-Item -ItemType Directory -Force -Path $artifact | Out-Null
$stage = 'validate control target'
Start-Transcript -Path (Join-Path $artifact 'bootstrap.log')
try {
    Copy-Item (Join-Path $PSScriptRoot 'target.json') (Join-Path $artifact 'target.json')
    python (Join-Path $PSScriptRoot 'control.py') validate
    $target = Get-Content (Join-Path $PSScriptRoot 'target.json') -Raw | ConvertFrom-Json
    if ($env:GITHUB_REPOSITORY -ne $target.repository) { throw 'Control jobs must run in palmoni5/flutter' }
    # A separate short-lived checkout; never change the custom engine workspace.
    $root = Join-Path ([IO.Path]::GetPathRoot($env:GITHUB_WORKSPACE)) 'otz-control'
    $source = Join-Path $root 'flutter'
    $depotTools = Join-Path $root 'depot_tools'
    if (Test-Path $root) { throw 'The baseline build directory already exists' }
    New-Item -ItemType Directory -Path $root | Out-Null

    $stage = 'verify Windows toolchain'
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
    $vs = & $vswhere -latest -products '*' -version '[17,18)' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
    if (-not $vs) { throw 'Visual Studio 2022 with C++ tooling is required' }
    $env:GYP_MSVS_OVERRIDE_PATH = $vs
    $msvc = (Get-Content (Join-Path $vs 'VC\Auxiliary\Build\Microsoft.VCToolsVersion.default.txt') -Raw).Trim()
    $winSdk = $target.windowsSdkVersion
    $kits = Join-Path ${env:ProgramFiles(x86)} 'Windows Kits\10'
    if (-not $msvc.StartsWith($target.visualCppVersionPrefix) -or -not (Test-Path (Join-Path $vs "VC\Tools\MSVC\$msvc\lib\x64\libcmt.lib"))) {
        throw "Required MSVC $($target.visualCppVersionPrefix)* x64 libraries are unavailable (found $msvc)"
    }
    if (-not (Test-Path (Join-Path $kits "Lib\$winSdk\um\x64\kernel32.lib"))) {
        throw "Windows SDK $winSdk x64 libraries are required"
    }
    @(
        "GYP_MSVS_OVERRIDE_PATH=$vs"
        "OTZARIA_MSVC_VERSION=$msvc"
        "OTZARIA_WINDOWS_SDK=$winSdk"
        "OTZARIA_CONTROL_SOURCE=$source"
        "OTZARIA_CONTROL_ROOT=$root"
    ) >> $env:GITHUB_ENV

    $stage = 'checkout exact official source'
    git config --global core.autocrlf false
    git config --global core.longpaths true
    git init "$source"
    git -C "$source" remote add origin $target.sourceRepository
    git -C "$source" fetch --no-tags --depth=1 origin $target.engineSourceRevision
    git -C "$source" checkout --detach FETCH_HEAD
    git -C "$source" fetch --no-tags --depth=1 origin $target.frameworkRevision
    python (Join-Path $PSScriptRoot 'control.py') source --source $source --out (Join-Path $artifact 'source-before-sync.json')

    $stage = 'verify official artifact stamp'
    $stampUrl = "https://storage.googleapis.com/flutter_infra_release/flutter/$($target.engineArtifactRevision)/engine_stamp.json"
    $stampPath = Join-Path $artifact 'official-engine-stamp.json'
    Invoke-WebRequest $stampUrl -OutFile $stampPath
    python (Join-Path $PSScriptRoot 'control.py') stamp --out $stampPath

    $stage = 'checkout pinned depot tools'
    git init "$depotTools"
    git -C "$depotTools" remote add origin https://chromium.googlesource.com/chromium/tools/depot_tools.git
    git -C "$depotTools" fetch --no-tags --depth=1 origin $target.depotToolsRevision
    git -C "$depotTools" checkout --detach FETCH_HEAD
    if ((git -C "$depotTools" rev-parse HEAD) -ne $target.depotToolsRevision) {
        throw 'Unexpected depot_tools revision'
    }
    "$depotTools" >> $env:GITHUB_PATH
    $env:Path = "$depotTools;$env:Path"

    $stage = 'synchronize pinned unpatched dependencies'
    Push-Location $source
    try {
        $gclient = Get-Content engine/scripts/standard.gclient -Raw
        if (-not $gclient.Contains('https://github.com/flutter/flutter.git') -or -not $gclient.Contains('"custom_deps": {},')) {
            throw 'The official gclient template changed; review it before measuring'
        }
        # Match the custom build's dependency downloads while retaining official source.
        $gclient = $gclient.Replace('"custom_deps": {},', @'
"custom_deps": {},
    "custom_vars": {
      "download_jdk": False,
      "download_android_deps": False,
      "setup_githooks": False,
    },
'@)
        Set-Content .gclient $gclient
        & (Join-Path $depotTools 'gclient.bat') sync --no-history --jobs=6 2>&1 |
            Tee-Object -FilePath (Join-Path $artifact 'gclient.log')
    }
    finally { Pop-Location }
    python (Join-Path $PSScriptRoot 'control.py') source --source $source --dependencies --out (Join-Path $artifact 'source-after-sync.json')

    $stage = 'prepare git executable for GN'
    if (-not (Get-Command git.bat -ErrorAction SilentlyContinue)) {
        $gitExe = (Get-Command git.exe -CommandType Application).Source
        $toolShims = Join-Path $root 'tool-shims'
        New-Item -ItemType Directory -Path $toolShims | Out-Null
        @('@echo off', ('"{0}" %*' -f $gitExe), 'exit /b %errorlevel%') |
            Set-Content -Encoding ascii (Join-Path $toolShims 'git.bat')
        "$toolShims" >> $env:GITHUB_PATH
        $env:Path = "$toolShims;$env:Path"
    }
    python -c "import subprocess; subprocess.check_call(['git.bat', '--version'])"
    [ordered]@{
        status = 'prepared'
        sourceCommit = $target.engineSourceRevision
        patchesApplied = @()
        depotToolsCommit = (git -C $depotTools rev-parse HEAD)
        visualCppVersion = $msvc
        windowsSdkVersion = $winSdk
        runnerImage = $env:ImageVersion
    } | ConvertTo-Json | Set-Content (Join-Path $artifact 'bootstrap-status.json')
}
catch {
    [ordered]@{ status = 'failed'; stage = $stage; error = $_.Exception.Message } |
        ConvertTo-Json | Set-Content (Join-Path $artifact 'bootstrap-status.json')
    throw
}
finally { Stop-Transcript }
