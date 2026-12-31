# Install the built app as a user would, build a site with its engine and Hugin,
# then open the window, close it, and check that the engine shut down cleanly.
$ErrorActionPreference = "Stop"
$setup = (Get-ChildItem app/release/*-setup.exe).FullName
$i = Start-Process $setup -ArgumentList "/S" -Wait -PassThru
if ($i.ExitCode) { throw "the installer exited with $($i.ExitCode)" }
$app = "$env:LOCALAPPDATA\Programs\terminus"

if (Get-ChildItem $app -Recurse | Where-Object Name -Match "^torch|transformers|segformer") {
  throw "the installer carries the segmentation stack"
}

# Only Windows itself on PATH: nothing may lean on the runner's Python or tools.
$python = (Resolve-Path .venv\Scripts\python.exe).Path
$path = $env:PATH
$env:PATH = "$env:SystemRoot\System32;$env:SystemRoot"
& $python packaging\smoke_build.py "$app\resources\engine\terminus-engine.exe" "$app\resources\hugin\bin"
if ($LASTEXITCODE) { throw "the site build failed" }

$out = New-Item -ItemType Directory -Force app/release/smoke
$log = "$env:APPDATA\terminus\logs\sidecar.log"
$p = Start-Process "$app\terminus.exe" -PassThru
try {
  $deadline = (Get-Date).AddSeconds(90)
  do {
    Start-Sleep 1
    $p.Refresh()
    if ($p.HasExited) { throw "the app exited with $($p.ExitCode)" }
    if ((Get-Date) -gt $deadline) { throw "no window after 90 s" }
  } until ($p.MainWindowTitle -eq "terminus" -and (Test-Path $log) -and (Select-String -Quiet "terminus sidecar" $log))
  Start-Sleep 5
  Add-Type -AssemblyName System.Windows.Forms, System.Drawing
  $b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
  $bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height
  [System.Drawing.Graphics]::FromImage($bmp).CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size)
  $bmp.Save("$out\window.png")

  # Reinstalling over a running app must refuse, not kill the engine before it parks.
  $engine = (Get-Process terminus-engine).Id
  $i = Start-Process $setup -ArgumentList "/S" -Wait -PassThru
  if (-not $i.ExitCode) { throw "the installer ran over a running app" }
  if (-not (Get-Process -Id $engine -ErrorAction SilentlyContinue) -or $p.HasExited) {
    throw "the installer killed the running app"
  }

  [void]$p.CloseMainWindow()
  if (-not $p.WaitForExit(30000)) { throw "the app did not quit" }
} finally {
  if (-not $p.HasExited) { taskkill /T /F /PID $p.Id }
  if (Test-Path $log) { Copy-Item $log $out }
}

# The window has gone and the engine is still parking: the installer must refuse then too.
$s = New-Object System.Diagnostics.ProcessStartInfo "$app\resources\engine\terminus-engine.exe", "--sites `"$env:TEMP\terminus-sites`""
$s.UseShellExecute = $false
$s.RedirectStandardInput = $true
$e = [System.Diagnostics.Process]::Start($s)
$i = Start-Process $setup -ArgumentList "/S" -Wait -PassThru
$alive = -not $e.HasExited
$e.StandardInput.Close()
if (-not $alive) { throw "the engine did not survive the installer" }
if (-not $i.ExitCode) { throw "the installer ran over a running engine" }
if (-not $e.WaitForExit(30000)) { throw "the engine did not stop when its stdin closed" }
$env:PATH = $path
if (-not (Select-String -Quiet "park: no scope linked" $log)) { throw "the engine did not reach its park" }
if (Get-Process terminus-engine -ErrorAction SilentlyContinue) { throw "the engine is still running" }
"smoke installer: ok"
