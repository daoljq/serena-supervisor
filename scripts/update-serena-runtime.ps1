param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]] $ExtraArgs
)

$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"

if (Test-Path $python) {
    & $python -m serena_supervisor update-serena-runtime --data-dir $root @ExtraArgs
    exit $LASTEXITCODE
}

$installed = Get-Command "serena-supervisor" -ErrorAction SilentlyContinue
if ($null -eq $installed) {
    throw "Neither local virtual environment nor installed serena-supervisor command was found."
}

& $installed.Source update-serena-runtime --data-dir $root @ExtraArgs
exit $LASTEXITCODE
