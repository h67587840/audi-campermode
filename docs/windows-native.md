# Windows 原生 Python 安裝

適用於使用 Python 3.13 和本機 NTFS 的 Windows 桌機。可以從 Git checkout 或 GitHub ZIP 安裝。請使用日常登入的 Windows 帳號執行 Python。資料目錄的 ACL 由程式管理，請選擇該帳號擁有的專用目錄，並避開網路磁碟、OneDrive 和 junction。

## 1. 安裝及離線驗證

把以下路徑換成這次解壓縮後包含 `pyproject.toml` 的資料夾。在已下載的 ZIP 上按右鍵，選擇「內容」並解除封鎖後再解壓縮。下列命令的執行原則只套用到這個 PowerShell 程序。

```powershell
Set-Location 'C:\Users\user\Documents\audi-campermode-windows'
Set-ExecutionPolicy -Scope Process Bypass -Force
.\scripts\Install-AudiWindows.ps1
.\scripts\Start-AudiWindows.ps1 -Simulate -Port 18080 -Mode Background
Invoke-RestMethod http://localhost:18080/health
Start-Process 'http://localhost:18080/'
```

模擬頁面可以用來測試開始和停止。結束時執行以下命令。模擬預設使用獨立的 `.private-simulation` 資料目錄。

```powershell
.\scripts\Start-AudiWindows.ps1 -Simulate -Mode Stop
```

## 2. 啟動正式服務

更新前請在原面板確認沒有執行中的車輛操作或露營模式，並安全停止舊服務。保留原始程式資料夾供回復使用。同一份資料目錄只供一個執行中的實例使用。若已有 `.private`，透過 `-DataDir` 指向原目錄以繼續使用其中最新的登入資料與 MCP 憑證。回復程式版本時也請使用這個資料目錄，避免還原已輪替的 Audi Token。

在已登入的 Windows 桌面開啟系統管理員 PowerShell 檢查代理。確認此服務沒有 Funnel 公開設定，並確認 HTTPS 根路徑只由 Tailscale Serve 轉送至 `http://127.0.0.1:8080`。若已正確設定 Serve，可略過最後一行。避免在路由器或其他代理建立公網轉送。此面板沒有登入驗證，請將 tailnet 存取權限限於授權裝置和帳號。

```powershell
$tailscaleExe = "$env:ProgramFiles\Tailscale\tailscale.exe"
& $tailscaleExe funnel status
& $tailscaleExe serve status
# 僅在確認此連接埠未啟用 Funnel 且需要新增私人代理時執行
& $tailscaleExe serve --bg http://127.0.0.1:8080
```

回到一般權限的 PowerShell，使用 Serve 實際顯示的 HTTPS origin。下列路徑會保留原始 ZIP 資料夾的既有資料。

```powershell
$privateData = 'C:\Users\user\Documents\audi-campermode\.private'
$origin = 'https://desktop-boffi9u.tail9e7599.ts.net'
.\scripts\Start-AudiWindows.ps1 -Mode Background -DataDir $privateData -HttpsOrigin $origin
Invoke-RestMethod http://localhost:8080/health
```

使用本機瀏覽器開啟 `http://localhost:8080/`，或在加入同一 tailnet 的 iPhone 上用 Safari 開啟 Serve 顯示的 HTTPS 網址。Windows 服務只監聽 IPv4 loopback，Host、Origin 和 CSRF 驗證仍由應用程式執行。若只使用本機，啟動時可省略 `-HttpsOrigin`。

## 3. 登入 Windows 時自動啟動及安全停止

自動啟動使用目前帳號的互動式登入排程。可以先用背景模式在目前工作階段啟動，下一次登入時排程才會自動開始。背景執行與自動啟動都使用相同的資料目錄與單一實例鎖。

```powershell
.\scripts\Start-AudiWindows.ps1 -Mode EnableAutostart -DataDir $privateData -HttpsOrigin $origin
.\scripts\Start-AudiWindows.ps1 -Mode Stop -DataDir $privateData
.\scripts\Start-AudiWindows.ps1 -Mode DisableAutostart -DataDir $privateData
```

日常停止服務時只需執行 `Stop`。它會透過私有資料目錄內的停止請求請求程式走完原本的關閉流程，最多等候三分鐘。若逾時，請檢查面板與車輛狀態。Windows 行程結束與車輛回報已關閉分別是兩項結果。故障排查可以使用 `-Mode Foreground` 查看啟動結果，並以 Ctrl+C 或另一個 PowerShell 的 `Stop` 關閉。

## 儲存保護

Windows 在建立私有檔案時設定 ACL，新檔預設授權目前的 Windows 帳號及 SYSTEM。接續使用的資料應由目前帳號擁有。以提升權限執行時，也支援由 Windows Administrators 群組擁有的既有資料。程式會拒絕未受保護或含有非信任對象的 ACL。讀寫會檢查檔案型別、拒絕 reparse point 與多重硬連結，並透過作業系統的檔案鎖協調程序。Token 先寫入同目錄的暫存檔並 flush，再由 Windows 以 write-through 重新命名取代。Linux、macOS 與 Docker 使用原有的 POSIX 檔案與目錄同步方式。

[Tailscale Serve 指令](https://tailscale.com/docs/reference/tailscale-cli/serve) · [Tailscale Funnel 狀態](https://tailscale.com/docs/reference/tailscale-cli/funnel)
