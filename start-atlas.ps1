# Starts USAID Atlas and opens it in your browser. Close this window to stop it.
Set-Location $PSScriptRoot
Start-Process "http://localhost:8765"
& "$PSScriptRoot\.venv\Scripts\python.exe" "$PSScriptRoot\server.py"
