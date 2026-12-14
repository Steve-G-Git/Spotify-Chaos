#Requires -Version 5.1

[CmdletBinding()]
param(
    [ValidateNotNullOrEmpty()]
    [string] $Curation = 'private\playlist-curation.public-labeled.toml',

    [ValidateNotNullOrEmpty()]
    [string] $TaskName = 'Spotify Chaos Daily'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$projectPath = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).ProviderPath
$pythonPath = Join-Path $projectPath '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
    throw "The Spotify Chaos virtual environment is missing: $pythonPath"
}

$curationPath = if ([IO.Path]::IsPathRooted($Curation)) {
    $Curation
} else {
    Join-Path $projectPath $Curation
}
if (-not (Test-Path -LiteralPath $curationPath -PathType Leaf)) {
    throw "The Spotify Chaos curation file is missing: $curationPath"
}
$curationPath = (Resolve-Path -LiteralPath $curationPath).ProviderPath

Push-Location -LiteralPath $projectPath
try {
    $versionOutput = @(& $pythonPath -m spotify_chaos --version)
    if ($LASTEXITCODE -ne 0 -or $versionOutput.Count -ne 1 -or $versionOutput[0] -ne '0.40.0') {
        throw 'Install Spotify Chaos 0.40.0 in the project virtual environment before registering the task.'
    }
} finally {
    Pop-Location
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$userSid = $identity.User.Value
$runnerArguments = '-m spotify_chaos playlist-scheduled-run --curation "{0}"' -f $curationPath
$taskPath = '\'
$existingTasks = @(
    Get-ScheduledTask -TaskName $TaskName -TaskPath $taskPath -ErrorAction SilentlyContinue |
        Where-Object TaskName -EQ $TaskName
)

if ($existingTasks.Count -gt 0) {
    $task = $existingTasks[0]
    $actions = @($task.Actions)
    if ($actions.Count -ne 1 -or
        $null -eq $actions[0].PSObject.Properties['Execute'] -or
        $actions[0].Execute -ne $pythonPath -or
        $actions[0].Arguments -cne $runnerArguments -or
        $actions[0].WorkingDirectory -ne $projectPath -or
        $task.Principal.UserId -notin @($userSid, $identity.Name)) {
        throw "A task named '$TaskName' already exists with a different action or user. Choose another task name."
    }
} else {
    # The earlier UTC trigger is 04:20 in summer and the later one is 04:20 in winter.
    $utcNow = [DateTime]::UtcNow
    $utcBoundaries = @(
        foreach ($hour in @(10, 11)) {
            $boundary = $utcNow.Date.AddHours($hour).AddMinutes(20)
            if ($boundary -le $utcNow) {
                $boundary = $boundary.AddDays(1)
            }
            $boundary.ToString("yyyy-MM-dd'T'HH:mm:ss'Z'", [Globalization.CultureInfo]::InvariantCulture)
        }
    )
    $xmlPython = [Security.SecurityElement]::Escape($pythonPath)
    $xmlArguments = [Security.SecurityElement]::Escape($runnerArguments)
    $xmlWorkingDirectory = [Security.SecurityElement]::Escape($projectPath)
    $definition = @"
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Run the Spotify Chaos public daily mix at 04:20 America/Denver.</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>$($utcBoundaries[0])</StartBoundary>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
    </CalendarTrigger>
    <CalendarTrigger>
      <StartBoundary>$($utcBoundaries[1])</StartBoundary>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
    </CalendarTrigger>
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
    <StartWhenAvailable>true</StartWhenAvailable>
    <WakeToRun>true</WakeToRun>
    <ExecutionTimeLimit>PT45M</ExecutionTimeLimit>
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
    $task = Register-ScheduledTask -TaskName $TaskName -TaskPath $taskPath -Xml $definition
}

$taskInfo = Get-ScheduledTaskInfo -InputObject $task
[PSCustomObject]@{
    TaskName = $task.TaskName
    State = $task.State
    NextRunTime = $taskInfo.NextRunTime
    LastRunTime = $taskInfo.LastRunTime
    LastTaskResult = $taskInfo.LastTaskResult
}
