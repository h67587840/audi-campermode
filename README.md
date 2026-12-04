# audi-campermode

用網頁查詢 Audi 車況、開關空調，以及管理露營空調接續。
支援台灣市場，需有已綁定車輛且可使用遠端空調的 myAudi 帳號。
已確認可用車型為 Audi A6 Avant e-tron；可用功能依車型與 Audi Connect 服務而異。

## 介面預覽

| 車況與空調 | 車況重點 | 露營模式 |
| --- | --- | --- |
| [<img src="docs/images/vehicle-climate.jpg" alt="車況與空調面板，顯示空調狀態、電池電量及單次開關操作" width="280">](docs/images/vehicle-climate.jpg) | [<img src="docs/images/vehicle-status.jpg" alt="車況重點面板，顯示門鎖、充電狀態與預估續航" width="280">](docs/images/vehicle-status.jpg) | [<img src="docs/images/camper-mode.jpg" alt="露營模式運作中的狀態、總時長上限與停止電量設定" width="280">](docs/images/camper-mode.jpg) |

## iPhone 雲端使用

若要在外使用 iPhone 的 Safari 控制車輛，並讓家裡的電腦可以關機，請依 [iPhone 雲端部署](docs/iphone-cloud.md) 設定雲端主機、HTTPS 和面板登入。

若要用家中的 Windows 桌機自架，請依 [Windows 原生 Python 安裝手冊](docs/windows-native.md) 啟動，並透過 Tailscale Serve 提供私有 HTTPS。

## Docker 安裝

需要已啟動的 Docker 與 Compose v2.1.1 以上版本，支援 amd64／arm64。
以下在執行 Docker 的電腦上操作，並保留本機 8080 埠供服務使用。

建立 `audi-campermode` 資料夾，在其中新增 `compose.yml`，貼上：

```yaml
services:
  campermode:
    image: ghcr.io/cyliang/audi-campermode:latest
    command: [serve, --host, 0.0.0.0]
    init: true
    restart: unless-stopped
    ports:
      - "127.0.0.1:8080:8080"
    volumes:
      - camper-private:/data
    read_only: true
    tmpfs:
      - /tmp:size=16m,mode=1777
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    stop_grace_period: 180s
    healthcheck:
      test:
        - CMD
        - python
        - -c
        - "from urllib.request import urlopen; urlopen('http://localhost:8080/health', timeout=2).read()"
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 10s
volumes:
  camper-private:
```

在該資料夾開啟終端機，執行：

```sh
docker compose up -d --wait
```

用同一台電腦的瀏覽器開啟 <http://localhost:8080/>：

1. 在「設定車輛」輸入 17 碼 VIN，按「儲存車輛」。
2. 按右上角「登入 Audi」，完成官方登入。
3. 使用讀取車況、請車更新、空調開關或露營模式。

若登入後停在無法開啟的 localhost 網址，複製該完整網址，回到「帳號與授權」的登入頁，
貼入「回呼網址」並按「完成 Audi 登入」。

要登出本服務或更換 VIN，展開底部「帳號與授權」，按「重設車輛與登入」並確認。
重設會清除已儲存的 VIN、Audi 登入與車況資料；有操作或露營會話進行中時須先結束。

露營模式預設 2 小時、電量到 30% 停止，可調整至最多 24 小時。
服務須持續運行，電腦不可休眠；重啟服務不會恢復露營會話。

更新時先確認沒有進行中的操作或露營會話，在原資料夾執行：

```sh
docker compose pull
docker compose up -d --wait
```

停止服務使用 `docker compose down`；保留原資料夾名稱供下次啟動。
啟動失敗時可用 `docker compose logs --tail=50` 查看錯誤。

## Python 安裝

Windows 使用 [Windows 原生 Python 安裝手冊](docs/windows-native.md)。

macOS／Linux、Python 3.11+ 使用者可依 [原始碼安裝說明](docs/development.md#python-安裝)啟動。

## 存取與資料

**UI 沒有使用者登入驗證，只供 localhost 或受限制的私網／VPN 使用，勿直接開放公網。**
可存取面板的人能查看保存車況並操作已登入的車輛。MCP token 不保護 UI 路由。
授權與車況保存在 Docker volume；`docker compose down -v` 會刪除這些資料。
預設只開放本機。在遠端伺服器或 NAS 部署時，可在瀏覽器所在的電腦執行 SSH 轉送
（將 `user@server` 換成伺服器的帳號與位址），保持連線後開啟相同的 localhost 網址：

```sh
ssh -N -L 8080:127.0.0.1:8080 user@server
```

其他私網存取方式見 [跨裝置存取](docs/deployment.md#跨裝置存取)。

[MCP 連線](docs/mcp.md) · [更新與備份](docs/deployment.md) · [露營模式](docs/camper-mode.md) ·
[開發與驗證](docs/verification.md) · [來源與授權](THIRD_PARTY_NOTICES.md)
