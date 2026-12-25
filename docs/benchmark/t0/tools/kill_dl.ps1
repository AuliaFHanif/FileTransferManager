Get-CimInstance Win32_Process -Filter "Name='curl.exe' OR Name='bash.exe'" |
  Where-Object { $_.CommandLine -like '*dl_all*' -or $_.CommandLine -like '*split_dl*' -or $_.CommandLine -like '*Qwen3-VL-4B-Instruct-Q4_K_M*' } |
  ForEach-Object { Write-Output ("kill " + $_.ProcessId + " " + $_.Name); Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
