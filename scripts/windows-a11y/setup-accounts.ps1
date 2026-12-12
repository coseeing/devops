[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$logPrefix = '[setup-accounts]'

# Fetch on the instance so credentials never cross SSM command parameters or output.
# AWS Windows base images do not necessarily include an AWS client.
$awsCli = Join-Path $env:ProgramFiles 'Amazon\AWSCLIV2\aws.exe'
if (-not (Test-Path -LiteralPath $awsCli)) {
    $installer = Join-Path $env:TEMP 'AWSCLIV2.msi'
    try {
        $ProgressPreference = 'SilentlyContinue'
        Invoke-WebRequest -Uri 'https://awscli.amazonaws.com/AWSCLIV2.msi' -OutFile $installer -UseBasicParsing
        $signature = Get-AuthenticodeSignature -FilePath $installer
        if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch '(^|, )O="?(Amazon Web Services, Inc\.|Amazon\.com Services LLC|Amazon\.com, Inc\.)"?(,|$)') {
            throw 'AWS CLI installer signature verification failed.'
        }
        $process = Start-Process msiexec.exe -ArgumentList @('/i', "`"$installer`"", '/qn', '/norestart') -Wait -PassThru
        if ($process.ExitCode -notin @(0, 3010)) { throw 'AWS CLI installation failed.' }
    } finally {
        Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue
    }
}
if (-not (Test-Path -LiteralPath $awsCli)) { throw 'AWS CLI executable was not found after installation.' }

function Set-LocalAccount {
    param(
        [string]$Name,
        [switch]$IsAdmin
    )

    $secretJson = & $awsCli secretsmanager get-secret-value --secret-id "windows-a11y/$Name" --region ap-northeast-1 --query SecretString --output text
    if ($LASTEXITCODE -ne 0) { throw "Failed to retrieve secret for $Name." }
    $credentials = $secretJson | ConvertFrom-Json -ErrorAction Stop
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
