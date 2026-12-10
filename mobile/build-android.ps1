# Build (and optionally install) the ClassUp Android app.
#   .\build-android.ps1                 # staging debug APK
#   .\build-android.ps1 -Install        # ...and install + launch on the USB-connected device
#   (staging only for now: the Android applicationId is fixed to za.co.classup.app.staging until
#    product flavours are added for production)
param(
    [switch]$Install
)
# Native tools write progress to stderr; Windows PowerShell 5.1 would treat that as fatal under 'Stop'.
$ErrorActionPreference = 'Continue'
$root = $PSScriptRoot

# Android Studio's bundled JDK 21 (Gradle/AGP don't support the system JDK 25 yet).
$env:JAVA_HOME = 'C:\Program Files\Android\Android Studio\jbr'
$env:ANDROID_HOME = "$env:LOCALAPPDATA\Android\Sdk"
# Java's NIO loopback socket fails under the 8.3 short TEMP path on this machine; use a plain one.
New-Item -ItemType Directory -Force C:\Temp\gradle-tmp | Out-Null
$env:TEMP = 'C:\Temp\gradle-tmp'; $env:TMP = $env:TEMP
$env:JAVA_TOOL_OPTIONS = "-Djdk.net.unixdomain.tmpdir=$env:TEMP -Djava.io.tmpdir=$env:TEMP"
$env:CLASSUP_ENV = 'staging'

Push-Location $root
try {
    npx cap sync android
    if ($LASTEXITCODE) { throw 'cap sync failed' }
    Push-Location android
    try {
        & .\gradlew.bat assembleDebug --console=plain
        if ($LASTEXITCODE) { throw 'gradle build failed' }
    } finally { Pop-Location }

    $apk = Join-Path $root 'android\app\build\outputs\apk\debug\app-debug.apk'
    Write-Host "APK: $apk"
    if ($Install) {
        $adb = "$env:ANDROID_HOME\platform-tools\adb.exe"
        $appId = 'za.co.classup.app.staging'
        & $adb install -r $apk
        & $adb shell am start -n "$appId/.MainActivity"
    }
} finally { Pop-Location }
