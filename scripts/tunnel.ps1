<#
Opens an SSM tunnel to the app, the database or Grafana, and keeps it open until Ctrl+C (or 60 minutes without traffic).

    scripts\tunnel.ps1 app          the app on http://localhost:8000
    scripts\tunnel.ps1 db           PostgreSQL on localhost:15432
    scripts\tunnel.ps1 grafana      Grafana on http://localhost:3000 (the monitoring server)
    scripts\tunnel.ps1 db -DryRun   only check and show what it would open

logs\tunnels.log (stays on this computer) gets a line when a tunnel opens and when it ends, with the time and the reason,
newest first:
    OPENED   the tunnel is ready
    CLOSED   Ctrl+C
    TIMEOUT  AWS ended it after 60 minutes without traffic. The window doesn't show that, so it is noticed later
    BROKEN   the connection was lost; the text is the error. It shows only when something uses the tunnel
    ENDED    ended for another reason, such as the evening stop of the servers
    FAILED   it didn't open, such as from outside the company network
    NOTE     under one of these: this computer was in standby while the tunnel was open
When a tunnel ends, the script asks AWS when the session ended there. AWS gives the time but no reason: TIMEOUT means that
AWS ended it first, and that it had been open for at least 60 minutes.
A tunnel without an end line: its window was closed, or the computer was switched off.

Needs two environment variables with AWS profile names (they are private, so they are not in this file):
    DATASITE_ADMIN_PROFILE    your login: looks up the server and the database
    DATASITE_TUNNEL_PROFILE   the operator role: opens the session (only from the company network)
Works in Windows PowerShell 5.1 and PowerShell 7.
#>
param(
    [Parameter(Mandatory = $true, Position = 0)][ValidateSet('app', 'db', 'grafana')][string]$Target,
    [int]$LocalPort = 0,
    [switch]$DryRun
)

$region = if ($env:AWS_REGION) { $env:AWS_REGION } else { 'eu-north-1' }
# A terminal opened before the variables were set doesn't have them yet: then read them from the user's settings
$adminProfile = if ($env:DATASITE_ADMIN_PROFILE) { $env:DATASITE_ADMIN_PROFILE } else { [Environment]::GetEnvironmentVariable('DATASITE_ADMIN_PROFILE', 'User') }
$tunnelProfile = if ($env:DATASITE_TUNNEL_PROFILE) { $env:DATASITE_TUNNEL_PROFILE } else { [Environment]::GetEnvironmentVariable('DATASITE_TUNNEL_PROFILE', 'User') }
if (-not $adminProfile -or -not $tunnelProfile) {
    Write-Host 'Set the two profile names once (they stay on this computer), then open a new terminal:'
    Write-Host "    [Environment]::SetEnvironmentVariable('DATASITE_ADMIN_PROFILE', '<your login profile>', 'User')"
    Write-Host "    [Environment]::SetEnvironmentVariable('DATASITE_TUNNEL_PROFILE', '<operator profile>', 'User')"
    exit 2
}
# Port on the server, the default port on this computer, and the server the session goes to
$remotePort = @{ app = 8000; db = 5432; grafana = 3000 }[$Target]
if ($LocalPort -eq 0) { $LocalPort = @{ app = 8000; db = 15432; grafana = 3000 }[$Target] }
$serverName = if ($Target -eq 'grafana') { 'aws-datasite-obs' } else { 'aws-datasite-app' }
$serverText = if ($Target -eq 'grafana') { 'monitoring server' } else { 'app server' }
# After this time without traffic AWS ends a session (idle_session_minutes in terraform/modules/operator-access)
$idleMinutes = 60

# Runs the AWS CLI with the admin profile and returns its text output, or stops with a message
function Get-AwsText {
    param([string[]]$Arguments, [string]$Problem)
    $output = & aws @Arguments --profile $adminProfile --region $region --output text
    if ($LASTEXITCODE -ne 0) {
        Write-Host "ERROR: $Problem"
        exit 1
    }
    return ($output | Out-String).Trim()
}

Get-AwsText @('sts', 'get-caller-identity', '--query', 'Arn') "the login has expired: aws login --profile $adminProfile" | Out-Null

$instance = Get-AwsText @(
    'ec2', 'describe-instances',
    '--filters', "Name=tag:Name,Values=$serverName", 'Name=instance-state-name,Values=running',
    '--query', 'Reservations[0].Instances[0].InstanceId'
) "the $serverText could not be looked up"
if ($instance -notmatch '^i-[0-9a-f]+$') {
    Write-Host "The $serverText is not running (weekdays 07:00-19:00 Berlin time)."
    exit 3
}

# The port on this computer must be free: often a tunnel is open already
$listener = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Loopback, $LocalPort)
try { $listener.Start(); $listener.Stop() }
catch {
    Write-Host "Port $LocalPort on this computer is in use: is a tunnel open already? Or choose another one with -LocalPort."
    exit 4
}

if ($Target -ne 'db') {
    $session = @(
        'ssm', 'start-session', '--target', $instance,
        '--document-name', 'AWS-StartPortForwardingSession',
        '--parameters', "portNumber=$remotePort,localPortNumber=$LocalPort"
    )
    $where = if ($Target -eq 'app') { "the app: http://localhost:$LocalPort  (try /health and /docs)" } else { "Grafana: http://localhost:$LocalPort" }
}
else {
    $database = Get-AwsText @(
        'rds', 'describe-db-instances', '--db-instance-identifier', 'aws-datasite-db',
        '--query', 'DBInstances[0].[DBInstanceStatus,Endpoint.Address]'
    ) 'the database could not be looked up'
    $status, $address = $database -split '\s+'
    if ($status -eq 'backing-up') {
        # RDS takes its daily backup 15:00-15:30 UTC (module rds-postgres); the database works normally meanwhile
        Write-Host 'The database is taking its daily backup (15:00-15:30 UTC); it works normally meanwhile.'
    }
    elseif ($status -in 'stopped', 'stopping', 'starting') {
        Write-Host "The database is '$status' (it runs on weekdays 07:00-19:00 Berlin time)."
        exit 3
    }
    elseif ($status -ne 'available') {
        Write-Host "The database is '$status', not available: try again in a few minutes."
        exit 3
    }
    $session = @(
        'ssm', 'start-session', '--target', $instance,
        '--document-name', 'AWS-StartPortForwardingSessionToRemoteHost',
        '--parameters', "host=$address,portNumber=5432,localPortNumber=$LocalPort"
    )
    $where = "PostgreSQL: localhost:$LocalPort  (PGHOST=localhost, PGPORT=$LocalPort, PGSSLMODE=require)"
}

$logFile = Join-Path (Join-Path (Split-Path $PSScriptRoot) 'logs') 'tunnels.log'

# Adds a line at the top of the log, so the file is rewritten. Several tunnels write to it: one at a time, and a busy file is tried
# again, or they would overwrite each other's lines. A log that can't be written stops nothing
function Write-TunnelLog {
    param([string]$What, [string]$Text, [datetime]$When = (Get-Date))
    $time = $When.ToString('yyyy-MM-dd HH:mm:ss zzz', [cultureinfo]::InvariantCulture)
    $line = '{0}  {1,-7}  {2,-7}  {3}' -f $time, $Target, $What, $Text
    foreach ($try in 1..10) {
        try {
            [System.IO.Directory]::CreateDirectory((Split-Path $logFile)) | Out-Null
            # 'Read': others may read the file meanwhile (an editor), but not write it
            $file = [System.IO.File]::Open($logFile, 'OpenOrCreate', 'ReadWrite', 'Read')
            try {
                $older = (New-Object System.IO.StreamReader($file)).ReadToEnd()
                $bytes = [System.Text.Encoding]::UTF8.GetBytes($line + [Environment]::NewLine + $older)
                $file.Position = 0
                $file.Write($bytes, 0, $bytes.Length)
            }
            finally { $file.Dispose() }
            return
        }
        catch { [System.Threading.Thread]::Sleep(50) }
    }
    Write-Host "The tunnel log could not be written: $logFile"
}

# When this computer was in standby since a moment, from the Windows System log: 506 = standby begins, 507 = it ends
function Get-StandbyTimes {
    param([datetime]$Since)
    if (-not (Get-Command Get-WinEvent -ErrorAction SilentlyContinue)) { return }
    $filter = @{ LogName = 'System'; ProviderName = 'Microsoft-Windows-Kernel-Power'; Id = 506, 507; StartTime = $Since }
    $begin = $null
    foreach ($entry in (Get-WinEvent -FilterHashtable $filter -ErrorAction SilentlyContinue | Sort-Object TimeCreated)) {
        if ($entry.Id -eq 506) { $begin = $entry.TimeCreated }
        elseif ($begin) {
            '{0:HH\:mm\:ss}-{1:HH\:mm\:ss}' -f $begin, $entry.TimeCreated
            $begin = $null
        }
    }
    if ($begin) { 'since {0:HH\:mm\:ss}' -f $begin }
}

# When a session started and ended in AWS. Open = AWS still shows it as open. Returns nothing if AWS doesn't answer, such as
# after the login has expired
function Get-AwsSession {
    param([string]$Id, [int]$Tries)
    foreach ($try in 1..$Tries) {
        if ($try -gt 1) { [System.Threading.Thread]::Sleep(1000) }
        $output = & aws ssm describe-sessions --state History --filters "key=SessionId,value=$Id" `
            --query 'Sessions[0].[StartDate,EndDate]' --output text --cli-connect-timeout 5 --cli-read-timeout 10 `
            --profile $adminProfile --region $region 2>$null
        if ($LASTEXITCODE -ne 0) { return }
        $start, $end = -split "$output"
        if ($end -and $end -ne 'None') {
            $invariant = [cultureinfo]::InvariantCulture
            return @{ Open = $false; Start = [datetimeoffset]::Parse($start, $invariant); End = [datetimeoffset]::Parse($end, $invariant) }
        }
    }
    return @{ Open = $true }
}

# Logs how the tunnel ended. $What and $Text say what this computer saw; AWS's times can show that the session was over before
function Write-TunnelEnd {
    param([string]$What, [string]$Text, [datetime]$When)
    # After Ctrl+C AWS needs a moment to end the session; a broken tunnel stays open there, so asking once is enough
    $aws = Get-AwsSession -Id $sessionId -Tries $(if ($What -eq 'BROKEN') { 1 } else { 3 })
    if (-not $aws) { $Text += '; when AWS ended it is not known (no answer, has the login expired?)' }
    elseif ($aws.Open) {
        if ($What -eq 'CLOSED') { $Text += ', but AWS still shows it as open: the connection was probably lost before' }
    }
    else {
        $late = $When - $aws.End.LocalDateTime
        $awsFirst = $late.TotalSeconds -gt 30
        # Without an error or Ctrl+C it was also AWS that ended it, only this time the program noticed
        if ($awsFirst -or $What -eq 'ENDED') {
            $day = if ($aws.End.LocalDateTime.Date -ne $When.Date) { 'yyyy-MM-dd ' } else { '' }
            $ended = 'AWS ended it ' + $aws.End.LocalDateTime.ToString($day + 'HH:mm:ss', [cultureinfo]::InvariantCulture)
            $noticed = if ($awsFirst) { 'noticed {0} min later' -f [math]::Floor($late.TotalMinutes) } else { 'noticed at once' }
            $berlin = [System.TimeZoneInfo]::ConvertTimeBySystemTimeZoneId($aws.End, 'W. Europe Standard Time').TimeOfDay
            if ($berlin -ge [timespan]'19:00' -and $berlin -lt [timespan]'19:15') {
                $What = 'ENDED'
                $Text = "$ended, when the servers stop (19:00 Berlin time), ${noticed}: $Text"
            }
            elseif (($aws.End - $aws.Start).TotalMinutes -ge $idleMinutes) {
                $What = 'TIMEOUT'
                $Text = "$ended after $idleMinutes min without traffic, ${noticed}: $Text"
            }
            else { $Text = "$ended, ${noticed}: $Text" }
        }
    }
    # The note is written first: newest first puts it under its line
    $standby = @(Get-StandbyTimes -Since $openedAt) -join ', '
    if ($standby) { Write-TunnelLog 'NOTE' "this computer was in standby $standby while the tunnel was open" $When }
    Write-TunnelLog $What $Text $When
    Write-Host "$What  $Text"
}

if ($DryRun) {
    Write-Host "Checks passed. It would open $where"
    Write-Host "through the $serverText, with the profile in DATASITE_TUNNEL_PROFILE."
    exit 0
}
Write-Host "Opening $where"
Write-Host 'Keep this window open; Ctrl+C closes the tunnel. It also closes after 60 minutes without traffic.'

# Shows what the program prints and keeps the last lines that aren't its usual ones: they say why a tunnel ended
$usual = '^\s*$|^Starting session with SessionId|opened for sessionId|^Waiting for connections|^Connection accepted'
$ErrorActionPreference = 'Continue' # 'Stop' would end the script at the program's first error line, before it is logged
$openedAt = $null
$sessionId = $null
$reasons = @()
$finished = $false
try {
    & aws @session --profile $tunnelProfile --region $region 2>&1 | ForEach-Object {
        # An empty line of the error output would otherwise become the name of PowerShell's error type
        $line = if ($_ -is [System.Management.Automation.ErrorRecord]) { $_.Exception.Message } else { "$_" }
        Write-Host $line
        if ($line -match 'opened for sessionId (\S+?)\.?$') {
            $openedAt = Get-Date
            $sessionId = $Matches[1]
            Write-TunnelLog 'OPENED' "localhost:$LocalPort, session $sessionId"
        }
        elseif ($line -notmatch $usual) { $reasons = @($reasons + $line.Trim() | Select-Object -Last 3) }
    }
    $code = $LASTEXITCODE
    $finished = $true
    $endedAt = Get-Date
}
finally {
    # Ctrl+C skips the rest of the script, but not this block
    if (-not $finished) {
        $now = Get-Date
        if ($openedAt) {
            Write-Host 'Closing; asking AWS when the session ended ...'
            Write-TunnelEnd 'CLOSED' ('Ctrl+C, open for {0} min' -f [math]::Floor(($now - $openedAt).TotalMinutes)) $now
        }
        else { Write-TunnelLog 'CLOSED' 'Ctrl+C before it opened' $now }
    }
}

$reason = if ($reasons) { $reasons -join ' / ' } else { "no message, exit code $code" }
if (-not $openedAt) {
    Write-TunnelLog 'FAILED' $reason
    exit $(if ($code) { $code } else { 5 })
}
# The program answers 0 even when the connection was lost, so its message decides too
$broken = $code -ne 0 -or $reason -match 'Cannot perform start session'
Write-TunnelEnd $(if ($broken) { 'BROKEN' } else { 'ENDED' }) $reason $endedAt
if ($broken) {
    exit $(if ($code) { $code } else { 5 })
}
exit 0
