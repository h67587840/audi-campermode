# 在 iPhone 的 Safari 使用控制面板

這套設定用 Linux 雲端主機持續運行 Audi 服務。在 iPhone 上可透過 Wi‑Fi 或 4G／5G 直接開啟面板。家裡的電腦可以關機。

## 準備主機與網域

- 使用一台有公網 IP 的 Linux 主機，安裝 Docker Engine 和 Compose **2.23.1 或更新版本**。
- 將一個網域或子網域的 DNS A 記錄指向主機公網 IPv4。如果另有 AAAA 記錄，也要指向可用的主機 IPv6。
- 允許外部連入 TCP 80、443，供 Caddy 核發憑證和提供 HTTPS。容器的 Audi 服務埠 8080 留在 Docker 網路。

## 設定和啟動

在雲端主機執行：

```sh
git clone https://github.com/h67587840/audi-campermode.git
cd audi-campermode
docker run --rm -it caddy:2-alpine caddy hash-password
```

依提示輸入一組專用的長密碼，複製輸出的 bcrypt 雜湊。用 `(umask 077; touch .env)` 建立私有設定檔，再用文字編輯器填入下列兩行。把範例網域和雜湊替換成你的值，保留雜湊外面的單引號，讓 Compose 保留其中的 `$` 字元。

```dotenv
CAMPER_DOMAIN=audi.example.com
CAMPER_PASSWORD_HASH='貼上完整的 bcrypt 雜湊'
```

`CAMPER_DOMAIN` 只填網域名稱。密碼、雜湊、Audi 回呼網址、VIN 和授權資料都只在自己的環境使用。

```sh
docker compose -f compose.cloud.yml config --quiet
docker compose -f compose.cloud.yml up -d --wait
curl -I https://audi.example.com/
```

未登入的 HTTPS 請求應收到 **401 Unauthorized**。若憑證或連線有問題，可查看 `docker compose -f compose.cloud.yml logs --tail=50 caddy`。

## 用 iPhone 登入與操作

1. 用 Safari 開啟自己的 HTTPS 網址。看到瀏覽器登入提示後，輸入帳號 `camper` 和剛才設定的面板密碼。
2. 在面板設定車輛 VIN，按「登入 Audi」，使用同一台 iPhone 完成官方登入。若 Audi 最後導向無法開啟的 `localhost` 頁面，複製該完整網址，回到 HTTPS 面板的「帳號與授權」，貼到「回呼網址」並完成登入。
3. 先讀取車況，在車輛停妥後測試單次開關空調。Q6 e-tron 的支援仍待實車確認。操作成功後，可以在 Safari 用「分享 → 加入主畫面」。

Caddy 提供公開 HTTPS 和面板密碼驗證，並封鎖外部 MCP 路徑。Audi 登入、VIN、車況與續用資料保存在雲端主機的 Docker volume。雲端版使用獨立容器專案和資料卷，初次部署須重新登入 Audi。露營會話在服務重啟時結束，更新前請先確定面板閒置。

參考 [Caddy 登入保護](https://caddyserver.com/docs/caddyfile/directives/basic_auth) 和 [Docker Compose configs](https://docs.docker.com/reference/compose-file/configs/)。
