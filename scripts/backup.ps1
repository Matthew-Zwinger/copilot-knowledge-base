#Requires -Version 7
<#
.SYNOPSIS
    Back up the knowledge base with pg_dump (custom format) and keep the newest -Keep dumps.
.DESCRIPTION
    Default destination: OneDrive for Business, else personal OneDrive, else ~\copilot-kb-backups,
    in a copilot-kb-backups folder. -Register adds a daily Windows scheduled task that runs this script.
    Restore: see README ("Backups").
#>
param([string]$Destination, [int]$Keep = 14, [switch]$Register, [string]$At = '12:30')
$ErrorActionPreference = 'Stop'

if (-not $Destination) {
    $base = @($env:OneDriveCommercial, $env:OneDrive, $HOME) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
    $Destination = Join-Path $base 'copilot-kb-backups'
}
New-Item -ItemType Directory -Force $Destination | Out-Null

if ($Register) {
    $pwsh = (Get-Process -Id $PID).Path
    $action = New-ScheduledTaskAction -Execute $pwsh `
        -Argument "-NoProfile -NonInteractive -File `"$PSCommandPath`" -Destination `"$Destination`" -Keep $Keep"
    $trigger = New-ScheduledTaskTrigger -Daily -At $At
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopIfGoingOnBatteries -AllowStartIfOnBatteries
    Register-ScheduledTask -TaskName 'copilot-kb-backup' -Action $action -Trigger $trigger -Settings $settings `
        -Description 'Daily pg_dump of the Copilot knowledge base' -Force | Out-Null
    Write-Host "Registered daily task 'copilot-kb-backup' at $At -> $Destination"
}

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$file = Join-Path $Destination "copilot_kb-$stamp.dump"
# pg_dump writes inside the container; piping binary output through PowerShell would corrupt it.
docker exec copilot-kb-db pg_dump -U kb -d copilot_kb -Fc -f /tmp/copilot_kb.dump
if ($LASTEXITCODE) { throw 'pg_dump failed (is the copilot-kb-db container running?)' }
docker cp copilot-kb-db:/tmp/copilot_kb.dump $file | Out-Null
if ($LASTEXITCODE) { throw 'docker cp failed' }
docker exec copilot-kb-db rm -f /tmp/copilot_kb.dump | Out-Null

Get-ChildItem $Destination -Filter 'copilot_kb-*.dump' | Sort-Object Name -Descending | Select-Object -Skip $Keep |
    Remove-Item -Force
Write-Host "Backup written: $file ($([math]::Round((Get-Item $file).Length / 1KB)) KB)"
