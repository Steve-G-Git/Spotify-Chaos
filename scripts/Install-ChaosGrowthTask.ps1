#Requires -Version 5.1

[CmdletBinding(SupportsShouldProcess)]
param(
    [ValidateNotNullOrEmpty()]
    [string] $Curation = 'private\playlist-curation.public-labeled.toml',
    [switch] $Uninstall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$taskName = 'Spotify Chaos Growth'
$description = 'Grow the local Spotify Chaos candidate pool every two hours.'
$projectPath = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).ProviderPath
$pythonPath = Join-Path $projectPath '.venv\Scripts\python.exe'
$curationPath = if ([IO.Path]::IsPathRooted($Curation)) {
    $Curation
} else {
    Join-Path $projectPath $Curation
}
# Keep removal available if the virtual environment or curation file was deleted.
$curationPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($curationPath)
$runnerArgumentFormat = '-m spotify_chaos playlist-grow --curation "{0}" --request-budget 10'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$userSid = $identity.User.Value
$task = Get-ScheduledTask -TaskPath '\' | Where-Object TaskName -EQ $taskName
$actions = @(if ($null -ne $task) { $task.Actions })

if (-not $PSBoundParameters.ContainsKey('Curation')) {
    # Recognize existing registrations and curation files that used the old default.
    $legacyCurationPath = Join-Path $projectPath 'private\playlist-curation.public-index.toml'
    $useLegacyCuration = if ($null -eq $task) {
        (-not (Test-Path -LiteralPath $curationPath -PathType Leaf) -and
            (Test-Path -LiteralPath $legacyCurationPath -PathType Leaf))
    } else {
        ($actions.Count -eq 1 -and $null -ne $actions[0].PSObject.Properties['Arguments'] -and
            $actions[0].Arguments -ceq ($runnerArgumentFormat -f $legacyCurationPath))
    }
    if ($useLegacyCuration) {
        $curationPath = $legacyCurationPath
    }
}
$runnerArguments = $runnerArgumentFormat -f $curationPath

if ($null -ne $task) {
    $owner = $task.Principal.UserId
    # Task Scheduler may return the local account name without its computer name.
    if ($owner -eq $identity.Name.Split('\')[-1] -and $owner -ne $identity.Name) {
        $account = [Security.Principal.NTAccount]::new($owner)
        $owner = $account.Translate([Security.Principal.SecurityIdentifier]).Value
    }
    if ($task.Description -cne $description -or
        $owner -notin @($userSid, $identity.Name) -or
        $actions.Count -ne 1 -or
        $null -eq $actions[0].PSObject.Properties['Execute'] -or
        $actions[0].Execute -ne $pythonPath -or
        $actions[0].WorkingDirectory -ne $projectPath -or
        $actions[0].Arguments -cne $runnerArguments) {
        throw "Refusing to change '$taskName'. Its owner, description or action differs from this installation."
    }
}

if ($Uninstall) {
    if ($null -eq $task) {
        Write-Output "'$taskName' is already absent."
    } elseif ($PSCmdlet.ShouldProcess($taskName, 'Unregister scheduled task')) {
        Unregister-ScheduledTask -InputObject $task -Confirm:$false
    }
    return
}

if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
    throw "The Spotify Chaos virtual environment is missing: $pythonPath"
}
if (-not (Test-Path -LiteralPath $curationPath -PathType Leaf)) {
    throw "The Spotify Chaos curation file is missing: $curationPath"
}
Push-Location -LiteralPath $projectPath
try {
    $versionOutput = @(& $pythonPath -m spotify_chaos --version)
    if ($LASTEXITCODE -ne 0 -or $versionOutput.Count -ne 1 -or $versionOutput[0] -ne '0.42.0') {
        throw 'Install Spotify Chaos 0.42.0 in the project virtual environment before registering the task.'
    }
} finally {
    Pop-Location
}

if ($null -eq $task) {
    # Use local time and offset checks from the evening warmup and morning publisher.
    $now = Get-Date
    $firstRun = $now.Date.AddHours(1).AddMinutes(35)
    while ($firstRun -le $now) {
        $firstRun = $firstRun.AddHours(2)
    }
    $boundary = $firstRun.ToString("yyyy-MM-dd'T'HH:mm:ss", [Globalization.CultureInfo]::InvariantCulture)
    $xmlPython = [Security.SecurityElement]::Escape($pythonPath)
    $xmlArguments = [Security.SecurityElement]::Escape($runnerArguments)
    $xmlWorkingDirectory = [Security.SecurityElement]::Escape($projectPath)
    $definition = @"
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>$description</Description></RegistrationInfo>
  <Triggers>
    <TimeTrigger>
      <Repetition><Interval>PT2H</Interval></Repetition>
      <StartBoundary>$boundary</StartBoundary>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="CurrentUser">
      <UserId>$userSid</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>false</StartWhenAvailable>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT20M</ExecutionTimeLimit>
  </Settings>
  <Actions Context="CurrentUser">
    <Exec>
      <Command>$xmlPython</Command>
      <Arguments>$xmlArguments</Arguments>
      <WorkingDirectory>$xmlWorkingDirectory</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@
    $target = "$taskName (start $boundary local, every two hours, signed in, no wake)"
    if (-not $PSCmdlet.ShouldProcess($target, "Register $pythonPath $runnerArguments")) {
        return
    }
    $task = Register-ScheduledTask -TaskName $taskName -TaskPath '\' -Xml $definition
}

$taskInfo = Get-ScheduledTaskInfo -InputObject $task
[PSCustomObject]@{
    TaskName = $task.TaskName
    State = $task.State
    NextRunTime = $taskInfo.NextRunTime
    Arguments = $task.Actions[0].Arguments
}
