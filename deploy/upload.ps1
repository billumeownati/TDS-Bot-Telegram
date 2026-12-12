# Copy the agent to your VM and run the installer there.
#   .\deploy\upload.ps1 -Ip 1.2.3.4 -Key $env:USERPROFILE\.ssh\your_vm_key
# Re-run it any time to push code updates (keeps .env and the Telegram session on the VM).
param(
    [string]$Ip,
    [string]$User = "ubuntu",           # "opc" on Oracle Linux images
    [string]$Key = "$env:USERPROFILE\.ssh\id_rsa",
    [switch]$BundleOnly                 # just build the archive
)
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$tgz = Join-Path $env:TEMP "tds-agent.tgz"

# Never ship secrets or local state.
tar --exclude=.venv --exclude=./data --exclude=./workspace --exclude=.env --exclude=__pycache__ `
    --exclude=*.session --exclude=*.session-journal --exclude=.git -czf $tgz -C $root .
if ($LASTEXITCODE -ne 0) { throw "tar failed" }
Write-Host "Bundle: $tgz ($([math]::Round((Get-Item $tgz).Length / 1KB)) KB)"
if ($BundleOnly) { tar -tzf $tgz; return }
if (-not $Ip) { throw "Pass -Ip <your VM's public IP>" }

scp -i $Key $tgz "${User}@${Ip}:~/tds-agent.tgz"
if ($LASTEXITCODE -ne 0) { throw "scp failed" }
ssh -i $Key -t "${User}@${Ip}" "rm -rf ~/tds-agent && mkdir -p ~/tds-agent && tar xzf ~/tds-agent.tgz -C ~/tds-agent && sudo bash ~/tds-agent/deploy/setup.sh"
