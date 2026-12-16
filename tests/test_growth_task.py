"""Run the installer with a temporary project and in-memory Task Scheduler doubles."""

import os
import shutil
import subprocess
import sys
import venv
from pathlib import Path

import pytest

POWERSHELL = shutil.which("powershell.exe" if os.name == "nt" else "pwsh")


@pytest.mark.skipif(not POWERSHELL, reason="PowerShell unavailable")
def test_growth_task_install_preview_and_removal(tmp_path):
    project = tmp_path / "Music & Chaos"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    curation = project / "private" / "playlist-curation.public-labeled.toml"
    curation.parent.mkdir()
    curation.touch()
    source = Path(__file__).resolve().parents[1] / "scripts" / "Install-ChaosGrowthTask.ps1"
    installer = source.read_text(encoding="utf-8")
    environment = project / ".venv"
    if os.name == "nt":
        venv.create(environment, with_pip=False)
    else:
        installer = installer.replace(
            "[Security.Principal.WindowsIdentity]::GetCurrent()",
            "[PSCustomObject]@{User = @{Value = 'S-1-5-21-123'}; Name = 'fixture'}",
        )
        (environment / "Scripts").mkdir(parents=True)
        (environment / "Scripts" / "python.exe").symlink_to(sys.executable)
    (scripts / source.name).write_text(installer, encoding="utf-8")
    (project / "spotify_chaos.py").write_text(
        "import os, sys\nassert sys.argv[1:] == ['--version']\nprint(os.environ['TEST_VERSION'])\n",
        encoding="utf-8",
    )
    harness = tmp_path / "exercise.ps1"
    harness.write_text(
        r"""
$ErrorActionPreference = 'Stop'
$installer = '.\Music & Chaos\scripts\Install-ChaosGrowthTask.ps1'
$root = (Resolve-Path '.\Music & Chaos').ProviderPath
$defaultCuration = Join-Path $root 'private\playlist-curation.public-labeled.toml'
$legacyCuration = Join-Path $root 'private\playlist-curation.public-index.toml'
$global:expectedCuration = $defaultCuration
$global:registered = $null
$global:writes = 0
function Get-ScheduledTask($TaskPath) {
    [PSCustomObject]@{TaskName = 'Spotify Chaos Daily'}
    [PSCustomObject]@{TaskName = 'Spotify Chaos Reserve Warmup'}
    if ($global:registered) { $global:registered }
}
function Get-ScheduledTaskInfo($InputObject) { @{NextRunTime = 'later'} }
function Register-ScheduledTask($TaskName, $TaskPath, [xml]$Xml) {
    $global:writes++
    $job = $Xml.Task
    $action = $job.Actions.Exec
    $trigger = $job.Triggers.TimeTrigger
    $root = (Resolve-Path '.\Music & Chaos').ProviderPath
    $expected = '-m spotify_chaos playlist-grow --curation "{0}" --request-budget 10' -f $global:expectedCuration
    if ($TaskPath -ne '\' -or $TaskName -ne 'Spotify Chaos Growth' -or
        $action.Command -ne (Join-Path $root '.venv\Scripts\python.exe') -or
        $action.WorkingDirectory -ne $root -or $action.Arguments -cne $expected -or
        $job.Principals.Principal.LogonType -ne 'InteractiveToken' -or
        $job.Settings.WakeToRun -ne 'false' -or $job.Settings.MultipleInstancesPolicy -ne 'IgnoreNew' -or
        $trigger.Repetition.Interval -ne 'PT2H' -or $trigger.StartBoundary -notmatch '[13579]:35:00$') {
        throw 'Unexpected registration'
    }
    $global:registered = [PSCustomObject]@{
        TaskName = $TaskName
        State = 'Ready'
        Description = $job.RegistrationInfo.Description
        Principal = @{UserId = $job.Principals.Principal.UserId}
        Actions = @([PSCustomObject]@{
            Execute = $action.Command
            WorkingDirectory = $action.WorkingDirectory
            Arguments = $action.Arguments
        })
    }
    $global:registered
}
function Unregister-ScheduledTask($InputObject, $Confirm) {
    if ($InputObject -ne $global:registered) { throw 'Wrong task' }
    $global:writes++
    $global:registered = $null
}
function Expect-Failure([scriptblock]$Run, $Message) {
    try { & $Run } catch {
        if ($_.Exception.Message -notlike $Message) { throw }
        return
    }
    throw 'Expected installer refusal'
}
$env:TEST_VERSION = '0.41.0'
Expect-Failure { & $installer } 'Install Spotify Chaos*'
$env:TEST_VERSION = '0.42.0'
New-Item -ItemType File -Path $legacyCuration | Out-Null
& $installer -WhatIf
if ($global:writes) { throw 'Preview changed a task' }
& $installer
& $installer
& $installer -Uninstall -WhatIf
$argsBefore = $global:registered.Actions[0].Arguments
$global:registered.Actions[0].Arguments = 'unrelated'
Expect-Failure { & $installer } 'Refusing*'
Expect-Failure { & $installer -Uninstall } 'Refusing*'
$global:registered.Actions[0].Arguments = $argsBefore
$owner = $global:registered.Principal.UserId
$global:registered.Principal.UserId = 'S-1-5-21-7654321-123456-123456-7890'
Expect-Failure { & $installer -Uninstall } 'Refusing*'
$global:registered.Principal.UserId = $owner
if ($global:writes -ne 1) { throw 'Unexpected registration count' }
$env:TEST_VERSION = 'uninstalled'
& $installer -Uninstall
& $installer -Uninstall
if ($global:writes -ne 2 -or $null -ne $global:registered) { throw 'Incorrect removal' }

$env:TEST_VERSION = '0.42.0'
Remove-Item -LiteralPath $defaultCuration
$global:expectedCuration = $legacyCuration
& $installer
New-Item -ItemType File -Path $defaultCuration | Out-Null
& $installer
Expect-Failure { & $installer -Curation $defaultCuration } 'Refusing*'
if ($global:writes -ne 3) { throw 'Legacy task was replaced' }
Remove-Item -LiteralPath $legacyCuration
& $installer -Uninstall
if ($global:writes -ne 4 -or $null -ne $global:registered) { throw 'Incorrect legacy removal' }
""",
        encoding="utf-8",
    )
    subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "RemoteSigned",
            "-File",
            str(harness),
        ],
        cwd=tmp_path,
        check=True,
        timeout=60,
    )
