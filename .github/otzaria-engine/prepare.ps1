$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

python (Join-Path $PSScriptRoot 'build_config.py') validate
$target = Get-Content (Join-Path $PSScriptRoot 'target.json') -Raw | ConvertFrom-Json
if ($env:GITHUB_REPOSITORY -ne $target.repository) { throw 'Builds must run in palmoni5/flutter' }
if ($env:OTZARIA_ARCH -notin @('x64', 'arm64')) { throw 'Unsupported target architecture' }
$artifact = Join-Path $env:GITHUB_WORKSPACE 'engine-artifacts'
New-Item -ItemType Directory -Path $artifact | Out-Null
# Keep paths short for upstream build steps that still use Windows MAX_PATH.
$root = Join-Path ([IO.Path]::GetPathRoot($env:GITHUB_WORKSPACE)) 'otz'
$source = Join-Path $root 'flutter'
$depotTools = Join-Path $root 'depot_tools'
New-Item -ItemType Directory -Path $root | Out-Null

$vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
$vs = & $vswhere -latest -products '*' -version '[17,18)' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (-not $vs) { throw 'Visual Studio 2022 with C++ tooling is required' }
$env:GYP_MSVS_OVERRIDE_PATH = $vs
$msvc = (Get-Content (Join-Path $vs 'VC\Auxiliary\Build\Microsoft.VCToolsVersion.default.txt') -Raw).Trim()
$winSdk = $target.windowsSdkVersion
$kits = Join-Path ${env:ProgramFiles(x86)} 'Windows Kits\10'
foreach ($arch in ('x64', $env:OTZARIA_ARCH | Select-Object -Unique)) {
    if (-not $msvc.StartsWith($target.visualCppVersionPrefix) -or -not (Test-Path (Join-Path $vs "VC\Tools\MSVC\$msvc\lib\$arch\libcmt.lib"))) {
        throw "Required MSVC $($target.visualCppVersionPrefix)* $arch libraries are unavailable (found $msvc)"
    }
    if (-not (Test-Path (Join-Path $kits "Lib\$winSdk\um\$arch\kernel32.lib"))) {
        throw "Windows SDK $winSdk $arch libraries are required"
    }
}
@(
    "GYP_MSVS_OVERRIDE_PATH=$vs"
    "OTZARIA_MSVC_VERSION=$msvc"
    "OTZARIA_WINDOWS_SDK=$winSdk"
    "OTZARIA_FLUTTER_SOURCE=$source"
    "OTZARIA_BUILD_ROOT=$root"
    "OTZARIA_DEPOT_TOOLS_REVISION=$($target.depotToolsRevision)"
) >> $env:GITHUB_ENV

git config --global core.autocrlf false
git config --global core.longpaths true
git init "$source"
git -C "$source" remote add origin "https://github.com/$($target.repository).git"
git -C "$source" fetch --no-tags --depth=1 origin $env:GITHUB_SHA
git -C "$source" checkout --detach FETCH_HEAD
git -C "$source" fetch --no-tags --depth=1 origin $target.engineSourceRevision
git -C "$source" fetch --no-tags --depth=1 https://github.com/flutter/flutter.git $target.frameworkRevision
python (Join-Path $PSScriptRoot 'build_config.py') verify-source $source --output (Join-Path $artifact 'source-composition.json')

$stampUrl = "https://storage.googleapis.com/flutter_infra_release/flutter/$($target.engineArtifactRevision)/engine_stamp.json"
$stampPath = Join-Path $artifact 'official-engine-stamp.json'
Invoke-WebRequest $stampUrl -OutFile $stampPath
$stamp = Get-Content $stampPath -Raw | ConvertFrom-Json
if ($stamp.git_revision -ne $target.engineSourceRevision -or $stamp.git_revision -ne $target.engineRevision -or $stamp.content_hash -ne $target.engineContentHash) {
    throw 'The official engine stamp does not match the pinned source and compatibility identity'
}
Copy-Item (Join-Path $PSScriptRoot 'target.json') (Join-Path $artifact 'target.json')
Copy-Item (Join-Path $PSScriptRoot 'native-patches.json') (Join-Path $artifact 'native-patches.json')

git init "$depotTools"
git -C "$depotTools" remote add origin https://chromium.googlesource.com/chromium/tools/depot_tools.git
git -C "$depotTools" fetch --no-tags --depth=1 origin $target.depotToolsRevision
git -C "$depotTools" checkout --detach FETCH_HEAD
if ((git -C "$depotTools" rev-parse HEAD) -ne $target.depotToolsRevision) {
    throw 'Unexpected depot_tools revision'
}
"$depotTools" >> $env:GITHUB_PATH
$env:Path = "$depotTools;$env:Path"

Push-Location $source
try {
    $gclient = Get-Content engine/scripts/standard.gclient -Raw
    if (-not $gclient.Contains('https://github.com/flutter/flutter.git') -or -not $gclient.Contains('"custom_deps": {},')) {
        throw 'The upstream gclient template changed; review it before building'
    }
    $gclient = $gclient.Replace('https://github.com/flutter/flutter.git', "https://github.com/$($target.repository).git")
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
    if ((git rev-parse HEAD) -ne $env:GITHUB_SHA -or
        (git -C engine/src/flutter/third_party/skia rev-parse HEAD) -ne $target.skiaRevision -or
        (git -C engine/src/flutter/third_party/dart rev-parse HEAD) -ne $target.dartRevision) {
        throw 'Dependency synchronization changed a pinned source revision'
    }
    if (git status --porcelain --untracked-files=no) { throw 'Dependency synchronization changed tracked Flutter sources' }
}
finally { Pop-Location }
(Get-PSDrive -Name ([IO.Path]::GetPathRoot($root).Substring(0, 1))) | Format-List Name, Used, Free

# GN invokes git.bat; hosted runners normally expose git.exe instead.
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
