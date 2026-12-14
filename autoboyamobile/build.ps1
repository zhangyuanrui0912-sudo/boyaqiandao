$ErrorActionPreference = 'Stop'
$mobileRoot = $PSScriptRoot
$env:JAVA_HOME = 'C:\Program Files\Java\jdk-21.0.11'
$env:ANDROID_HOME = Join-Path $mobileRoot 'tools\android-sdk'
$env:ANDROID_USER_HOME = Join-Path $mobileRoot 'tools\android-user'
$env:GRADLE_USER_HOME = Join-Path $mobileRoot 'tools\gradle-cache'
$env:TEMP = Join-Path $mobileRoot 'tools\temp'
$env:TMP = $env:TEMP
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PIP_CACHE_DIR = Join-Path $mobileRoot 'tools\pip-cache'
New-Item -ItemType Directory -Force -Path $env:TEMP,(Join-Path $mobileRoot 'signing') | Out-Null
$mobileKey = Join-Path $mobileRoot 'signing\mobile-local.jks'
if (-not (Test-Path -LiteralPath $mobileKey)) {
    & "$env:JAVA_HOME\bin\keytool.exe" -genkeypair -keystore $mobileKey -storepass autoboya-local -keypass autoboya-local -alias mobile -keyalg RSA -keysize 3072 -validity 10000 -dname 'CN=AutoBoya Local, OU=Personal, O=AutoBoyaMobile, C=CN'
    if ($LASTEXITCODE -ne 0) { throw 'Signing key creation failed' }
}
Push-Location -LiteralPath $mobileRoot
try {
    & '.\tools\gradle-8.11.1\bin\gradle.bat' --no-daemon --console=plain assembleRelease
    if ($LASTEXITCODE -ne 0) { throw 'APK build failed' }
    New-Item -ItemType Directory -Force -Path (Join-Path $mobileRoot 'dist') | Out-Null
    Copy-Item -LiteralPath '.\app\build\outputs\apk\release\app-release.apk' -Destination '.\dist\AutoBoyaMobile-0.1.8.apk'
} finally { Pop-Location }
