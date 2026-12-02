# Runs on the temp bake instance after the reboot, right before the snapshot.
$ErrorActionPreference = 'Stop'

& 'C:\Windows\System32\nvidia-smi.exe'
if ($LASTEXITCODE -ne 0) { throw "nvidia-smi failed ($LASTEXITCODE)" }

$defender = (Get-WindowsFeature -Name Windows-Defender).InstallState
Write-Output "Windows-Defender: $defender"
if ($defender -eq 'Installed' -or $defender -eq 'UninstallPending') { throw 'Windows Defender is still installed' }

# Reset EC2Launch run-once state so nodes launched from the AMI run their user
# data (the EKS bootstrap). This must be the last step before create-image.
$stateDir = 'C:\ProgramData\Amazon\EC2Launch\state'
Remove-Item "$stateDir\.run-once", "$stateDir\state.json", "$stateDir\previous-state.json" -Force -ErrorAction SilentlyContinue
Write-Output 'EC2Launch state reset'
