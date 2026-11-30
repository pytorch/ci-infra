# Runs on the temp bake instance before the reboot (see ../bake.sh).
$ErrorActionPreference = 'Stop'

# NVIDIA GRID driver from AWS's driver bucket. GRID runs the GPU in WDDM mode,
# which process-isolated containers need (the datacenter driver doesn't).
$url = 'https://ec2-windows-nvidia-drivers.s3.us-east-1.amazonaws.com/grid-20.0/595.97_grid_win10_win11_server2022_server2025_64bit_dch_international_aws_swl.exe'
$out = 'C:\driver59597.exe'
Write-Output 'downloading NVIDIA driver...'
curl.exe -fsSL -o $out $url
if ($LASTEXITCODE -ne 0) { throw "driver download failed ($LASTEXITCODE)" }
Write-Output 'installing NVIDIA driver...'
$p = Start-Process -FilePath $out -ArgumentList '-s', '-noreboot' -Wait -PassThru
Write-Output "installer exit code=$($p.ExitCode)"
Remove-Item $out -Force

# Defender scans container image layers as they unpack, slowing pulls. Removal
# finishes on the next reboot, which the bake script does before snapshotting.
Write-Output 'removing Windows Defender...'
Uninstall-WindowsFeature -Name Windows-Defender | Out-String | Write-Output
