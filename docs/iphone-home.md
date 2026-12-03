# 用 Windows 桌機自架 iPhone 控制面板

這套設定把 Audi 服務跑在家中的 Windows 桌機。iPhone 在外面可用 4G／5G 透過 HTTPS 直接開啟。桌機與 Docker Desktop 在使用期間要保持運行。

## 第一次準備

1. 啟動 Docker Desktop，確認左下角顯示 **Engine running**，並使用 Linux 容器。將 Windows 的睡眠設為使用電源時保持清醒。可在 Docker Desktop 設定登入 Windows 時自動啟動。
2. 在桌機執行 `ipconfig`，找出正在使用的網路介面之區域網路 IPv4。在路由器替這台桌機保留該位址，再將外部 **TCP 80 和 443** 分別轉送到桌機的 **TCP 80 和 443**。若 Windows 防火牆擋住連線，允許這兩個 TCP 埠的入站連線。不要轉送 8080 或使用 DMZ。
3. 確認路由器的 WAN IPv4 是可從外部連入的公網 IPv4。若使用電信商 CGNAT，單靠路由器的連接埠轉送無法供外部連線，需請電信商提供可入站的公網 IP，或另行配置具存取控制的隧道。
4. 將自己的網域或 [Duck DNS 子網域](https://www.duckdns.org/) 指向家裡的公網 IPv4。若公網位址會變，位址變更後要更新 DNS。A 記錄使用公網 IP，路由器的轉送目標使用桌機的區網 IP。

## 在 Windows PowerShell 啟動

如果已安裝 Git，在準備存放專案的資料夾開啟 PowerShell 後執行：

```powershell
git clone https://github.com/h67587840/audi-campermode.git audi-campermode-home
Set-Location audi-campermode-home
.\scripts\Start-AudiHome.ps1
```

也可以從 [專案首頁](https://github.com/h67587840/audi-campermode) 用 **Code → Download ZIP** 下載並解壓縮，再從解壓縮的專案根目錄執行最後一行。若 Windows 封鎖下載的腳本，可先檢視腳本，再從該目錄執行 `Unblock-File -LiteralPath .\scripts\Start-AudiHome.ps1`。

第一次執行會詢問公開網址，接著由 Caddy 提示輸入專用面板密碼。Caddy 顯示 bcrypt 雜湊後，將雜湊貼到腳本提示。腳本把網域和雜湊存進本機的 `.env.home`。之後在原資料夾再執行同一支腳本即可沿用設定。既有的本機版使用另一份 Docker 資料卷，家用 HTTPS 版首次啟動後需重新設定車輛並登入 Audi。

## 從 iPhone 驗證

1. 關閉 iPhone 的 Wi‑Fi，用行動網路打開腳本顯示的 HTTPS 網址。用面板帳號 `camper` 和原始密碼登入。出現憑證警告時，先檢查 DNS、外部轉送和 Caddy 日誌。
2. 看到面板後，按 [Safari 登入步驟](iphone-cloud.md#用-iphone-登入與操作) 在面板設定 VIN 和 Audi 授權。先讀取車況，再在停妥時測試空調。
3. 若 Safari 連不上，在專案根目錄執行下方指令。容器啟動成功只表示本機服務已啟動，外部 DNS 和連接埠仍須用行動網路驗證。

```powershell
docker compose --env-file .env.home -f compose.cloud.yml ps
docker compose --env-file .env.home -f compose.cloud.yml logs --tail=50 caddy
```

參考 [Docker Desktop 啟動設定](https://docs.docker.com/desktop/settings-and-maintenance/settings/#general)。
