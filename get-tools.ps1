# Downloads restic, rclone, mpv and ffmpeg into bin/, in exactly the versions Burrow is tested with.
# With names (get-tools.ps1 mpv ffmpeg) it downloads only those.
param([string[]] $Only)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'  # Showing progress makes Windows PowerShell very slow.

$tools = @(
    @{
        Name     = 'restic'
        Programs = @('restic')
        Url      = 'https://github.com/restic/restic/releases/download/v0.20.0/restic_0.20.0_windows_amd64.zip'
        Sha256   = 'bba9061c3dce081701ab353ec8cb73a78be73b71a538aad560f2d1067602b7fe'
    },
    @{
        Name     = 'rclone'
        Programs = @('rclone')
        Url      = 'https://github.com/rclone/rclone/releases/download/v1.76.1/rclone-v1.76.1-windows-amd64.zip'
        Sha256   = 'dd427474e0cdb8bf1461c742340c893f153ec7bede92e5c1c80659248ec1dfa8'
    },
    @{
        Name     = 'mpv'
        Programs = @('mpv')
        Url      = 'https://github.com/mpv-player/mpv/releases/download/v0.42.0/mpv-v0.42.0-x86_64-pc-windows-msvc.zip'
        Sha256   = '8dd69cbab079086765fa5d873c09513b2834b85d146c1301718a757e8c0595ef'
    },
    @{
        Name     = 'ffmpeg'
        Programs = @('ffmpeg', 'ffprobe')
        Url      = 'https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip'
        Sha256   = 'b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd'
    }
)

$bin = Join-Path $PSScriptRoot 'bin'
New-Item -ItemType Directory -Force $bin | Out-Null

foreach ($tool in $tools) {
    if ($Only -and $tool.Name -notin $Only) { continue }
    Write-Host "Downloading $($tool.Name)"
    $folder = Join-Path ([IO.Path]::GetTempPath()) "burrow-$([guid]::NewGuid())"
    New-Item -ItemType Directory $folder | Out-Null
    try {
        $zip = Join-Path $folder 'download.zip'
        Invoke-WebRequest $tool.Url -OutFile $zip -UseBasicParsing
        if ((Get-FileHash $zip -Algorithm SHA256).Hash -ne $tool.Sha256) {
            throw "$($tool.Name): the checksum does not match"
        }
        Expand-Archive $zip $folder
        foreach ($program in $tool.Programs) {
            $file = Get-ChildItem $folder -Recurse -Filter "$program*.exe" | Select-Object -First 1
            Copy-Item $file.FullName (Join-Path $bin "$program.exe") -Force
        }
    }
    finally {
        Remove-Item $folder -Recurse -Force
    }
}
