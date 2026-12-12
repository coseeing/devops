[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$logPrefix = '[setup-accounts]'

# AWS Tools for PowerShell is included in the AWS Windows base image. Fetch on the
# instance so credentials never cross SSM command parameters or command output.
Import-Module AWSPowerShell -ErrorAction Stop

function Set-LocalAccount {
    param(
        [string]$Name,
        [switch]$IsAdmin
    )

    $secret = Get-SECSecretValue -SecretId "windows-a11y/$Name" -Region 'ap-northeast-1' -ErrorAction Stop
    $credentials = $secret.SecretString | ConvertFrom-Json -ErrorAction Stop
    if ($credentials.username -cne $Name -or [string]::IsNullOrEmpty($credentials.password)) {
        throw "Secret for $Name must contain the matching username and a nonempty password."
    }
    $securePassword = ConvertTo-SecureString $credentials.password -AsPlainText -Force

    $existing = Get-LocalUser -Name $Name -ErrorAction SilentlyContinue
    if ($existing) {
        Write-Output "$logPrefix Account $Name exists, resetting password."
        Set-LocalUser -Name $Name -Password $securePassword -PasswordNeverExpires:$true
    } else {
        Write-Output "$logPrefix Creating account $Name."
        New-LocalUser -Name $Name -Password $securePassword -PasswordNeverExpires:$true -AccountNeverExpires | Out-Null
    }

    if ($IsAdmin) {
        if (-not (Get-LocalGroupMember -Group 'Administrators' -Member $Name -ErrorAction SilentlyContinue)) {
            Add-LocalGroupMember -Group 'Administrators' -Member $Name
        }
    } else {
        if (Get-LocalGroupMember -Group 'Administrators' -Member $Name -ErrorAction SilentlyContinue) {
            Remove-LocalGroupMember -Group 'Administrators' -Member $Name
        }
    }

}

Set-LocalAccount -Name 'coseeing' -IsAdmin
Set-LocalAccount -Name 'user'
