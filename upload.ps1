$filePath = "test_trades.csv"
$uri = "http://localhost:8001/api/trades/upload"
$fileBytes = [System.IO.File]::ReadAllBytes($filePath)
$boundary = [System.Guid]::NewGuid().ToString()
$crlf = "`r`n"
$body = (
    "--$boundary",
    "Content-Disposition: form-data; name=`"file`"; filename=`"test_trades.csv`"",
    "Content-Type: text/csv",
    "",
    ([System.Text.Encoding]::Default.GetString($fileBytes)),
    "--$boundary--"
) -join $crlf

Invoke-RestMethod -Uri $uri -Method Post -ContentType "multipart/form-data; boundary=`"$boundary`"" -Body $body
