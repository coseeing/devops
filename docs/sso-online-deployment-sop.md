# SSO 線上部署 SOP

這是 SSO 線上部署（dev、prod）唯一的 SOP，取代原本 devops 的 `docs/sso-deployment-sop.md` 與 SSO repo 的 `docs/sso-deploy-prerequisites-sop.md`。本機開發仍以 `coseeing/SSO` 的 README 為準。

本 SOP 適用於 `coseeing/SSO` 的 Kratos、Hydra、Kratos schemas、Oathkeeper 與 center，部署目標固定為 AWS 帳號 `622913514517`、Region `ap-northeast-1`。prod 使用 `sso.coseeing.org` 與 `/data/sso-prod`；dev 使用 `sso-dev.coseeing.org` 與 `/data/sso-dev`。新的兩套環境都在 `coseeing-stack-v2` 這台主機上（EC2 `coseeing-instance`，`i-02a1656d9b919d1d1`）。**舊的 prod SSO 在另一台主機上**，devops 這邊無法操作它，由能操作它的人配合維護窗口與 dump；prod 切換是把 `sso.coseeing.org` 的 DNS 從舊主機改指向 `coseeing-instance`（D 節）。新 stack 的每個名稱仍都帶 `-prod`／`-dev`，不與舊式 stack 的名稱共用（A.5）。

dev 的資料來自 prod 的 mysqldump（`kratos`、`hydra` 匯入 `kratos_dev`、`hydra_dev`），所以 dev 有真實使用者：dev 必須使用與 prod 完全相同的 Hydra/Kratos 加密 secret，而且 dev 的信一律送進本機的 mail sink（mailpit），不寄給真人（C 節）。

部署分成兩段：SSO repo 的 `upload-to-ecr` workflow 建置五個映像檔，devops repo 的 `Run Ansible` workflow（`deploy_type=sso`）再把指定環境更新到主機。映像檔推上 ECR 之後的設定（Secrets Manager、產生 secret、RDS database 與帳號、Hydra admin client、健康檢查）都由同一個 playbook 處理，而且每一步都是「沒有才建立」，重跑不會重新產生或覆蓋任何既有值。

## 0. 人工步驟總覽

只剩下列事情需要人做，其餘都由 `Run Ansible` 自動完成：

| # | 人工步驟 | 何時 | 為何不能自動化 |
| --- | --- | --- | --- |
| 1 | 建立五個 ECR repositories、SSO repo 的 OIDC role 與 variables（A.1、A.4） | 一次 | 在映像檔建置之前，不屬於部署流程 |
| 2 | 給 devops GitHub role 加 IAM 權限（A.2） | 一次 | IAM 變更需由帳號管理者審核 |
| 3 | Google OAuth client、Gmail app password，填進 `dev/sso`／`prod/sso`（A.3） | 每個環境一次 | 只能在 Google 主控台取得 |
| 4 | 把舊 prod 實際使用的三個 Hydra/Kratos 加密 secret 填進 `prod/sso`（D.1），再原樣複製到 `dev/sso`（C.1） | 一次；之後每次 prod 輪換加密 secret 都要再同步到 dev | 必須是舊站實際用的值，否則搬過來的資料解不開；dev 用 prod 的資料，所以也要同一組值 |
| 5 | dev 的 DNS 記錄（A.5） | 一次 | 在 Cloudflare 操作 |
| 6 | 設定 GitHub variable `SSO_DEV_FROM_DUMP=true`（C.1） | 一次 | repository 設定，不屬於部署流程 |
| 7 | dev：清空 `hydra_dev`／`kratos_dev`（`Run Ansible` 的 `sso_dev_reset_id`），把 prod dump 改名匯入（C.2–C.4） | 一次；之後要重新同步 dev 資料時再做 | dump 檔不在 devops 能存取的地方；playbook 在此暫停 |
| 8 | dev：把 a11yvillage client 指向 dev 網站（C.5） | 每次匯入 dump 後 | dump 帶來的是 prod 的 client 設定 |
| 9 | prod：舊主機進入維護、取得新的 dump、匯入 RDS（D.4） | 切換一次 | 舊主機由其他人操作；playbook 在此暫停 |
| 10 | prod：把 `sso.coseeing.org` 的 DNS 改指向 `coseeing-instance`（D.7） | 切換一次 | 在 Cloudflare 操作，切換時機由負責人決定 |
| 11 | 驗證清單（E） | 每次上線 | 需要人登入、收信、2FA 與判斷 |

整體順序：

1. 完成 A 節（ECR、IAM、Google、Gmail、DNS、Traefik 確認）。
2. 建立 `prod/sso` 並填入舊 prod 的三個加密 secret 與 Google/Gmail key（D.1）。dev 每次部署都會拿 `dev/sso` 與它比對，所以要先有。
3. dev：C 節（從 prod dump 匯入），E 節驗證。
4. prod：D 節切換（需維護窗口，需舊主機負責人配合），E 節驗證，F.3 第一次輪換，並把輪換後的值同步到 `dev/sso`（F.4）。
5. 通知其他開發者後，才合併 `coseeing/SSO#18`（G 節）。

## A. 一次性人工設定

### 1. 建立五個 ECR repositories

在 `ap-northeast-1` 建立下列 private repositories。名稱不可加環境後綴；環境由可覆蓋的 `prod`、`dev` tag 區分，tag immutability 維持 mutable。

- `sso-kratos`
- `sso-hydra`
- `sso-kratos-schemas`
- `sso-oathkeeper`
- `sso-center`

SSO workflow 的 OIDC role 需要這五個 repository 的 push 權限。承載 SSO 的 EC2 instance role 只需要 ECR pull 權限，不應取得 push 或 repository 管理權限。

### 2. devops GitHub role 的 IAM 權限

`Run Ansible` 在 GitHub runner 上讀寫 Secrets Manager（用 GitHub Environment `a11y-village-production` 的 `AWS_GITHUB_ACTION_ROLE`）。該 role 需要：

| Action | Resource | 用途 |
| --- | --- | --- |
| `secretsmanager:GetSecretValue`、`secretsmanager:CreateSecret`、`secretsmanager:PutSecretValue` | `arn:aws:secretsmanager:ap-northeast-1:622913514517:secret:prod/sso-??????`、`...:secret:dev/sso-??????` | 讀取、建立 secret、補上缺少的 key、輪換 |
| `secretsmanager:GetSecretValue` | `arn:aws:secretsmanager:ap-northeast-1:622913514517:secret:rds!db-dcb3e80b-c4ab-4ccd-ba72-e9bcb2917708-??????` | 每次執行時讀取 RDS 管理帳號（RDS 會自動輪換，不另存副本） |
| `kms:Decrypt`（建立 secret 時另需 `kms:GenerateDataKey`） | 上述 secret 使用的 KMS key | 只有在 secret 使用 customer-managed key 時才需要；預設的 `aws/secretsmanager` key 不用另外授權 |

尾端六個 `?` 對應 Secrets Manager 自動附加的 suffix，不可省略。dev 的部署也會唯讀 `prod/sso`（只比對加密 secret 是否相同，log 只有 key 名稱），上表的 `GetSecretValue` 已涵蓋。CreateSecret 若要限制在這兩個名稱，可用 `secretsmanager:Name` condition。

主機本身以 `aws ecr get-login-password` 登入 ECR（`common/post-common.yml`）。已唯讀確認（2026-12-05）：instance profile `coseeing-stack-v2-EC2InstanceProfile-…` 的 role `coseeing-ec2-common` 掛有客戶管理的 `AmazonElasticContainerRegistryPrivateAccess`，內容是 `ecr:GetAuthorizationToken` 等（resource `*`）加上對本帳號所有 repository 的 `ecr:*`，所以 pull 已涵蓋，不需新增權限。

後續強化（不阻擋部署）：這個 role 權限過寬。ECR policy 同時允許 push 與 repository 管理（`ecr:*`、`ecr:PutImage`），另外還掛了 `AmazonRDSFullAccess`、`AmazonS3FullAccess`、`AmazonVPCFullAccess`、`SecretsManagerReadWrite`、`AmazonAthenaFullAccess`。SSO 只需要五個 repository 的 pull（`ecr:BatchGetImage`、`ecr:GetDownloadUrlForLayer`、`ecr:GetAuthorizationToken`）；Secrets Manager 與 RDS 管理帳號都由 GitHub runner 讀取，主機不需要。收斂前先確認同主機上其他服務的實際需求。

網路：`coseeing-stack-v2` 的 security group 必須能連到 RDS `coseeing-main`（`coseeing-main.c36wy6akucw9.ap-northeast-1.rds.amazonaws.com:3306`）；不要把 RDS 3306 開放給公網。主機需能從 Docker Hub 拉 `curlimages/curl:8.7.1`（health check 與 Hydra admin API 呼叫用）。

### 3. Secrets Manager：只需人工填的 key

playbook 會自動建立 `dev/sso`、`prod/sso`（Plaintext JSON），並補上所有能產生的 key。人只需要填下表標「人工」的 key；可以在第一次執行前先建立 secret，也可以等第一次執行建立後再補（playbook 會停下並列出缺哪些 key）。

| Key | 來源 | 說明 |
| --- | --- | --- |
| `KRATOS_GOOGLE_CLIENT_ID`、`KRATOS_GOOGLE_CLIENT_SECRET` | 人工 | Google OAuth client；redirect URI 為 `https://<domain>/kratos/self-service/methods/oidc/callback/google` |
| `KRATOS_GMAIL_ADDRESS`、`KRATOS_GMAIL_APP_PASSWORD` | 人工 | Kratos courier 寄件帳號與 app password |
| `HYDRA_SYSTEM_SECRET`、`KRATOS_COOKIE_SECRET`、`KRATOS_CIPHER_SECRET` | **prod：人工**（D.1）；**dev（從 prod dump 匯入）：人工，從 `prod/sso` 原樣複製**（C.1）；dev（空 database，C.6）：自動產生 | `KRATOS_CIPHER_SECRET` 長度必須剛好 32 |
| `HYDRA_DSN`、`KRATOS_DSN` | 自動 | 連同 MySQL 帳號一起產生；見 B 節 |
| `OATHKEEPER_SHARED_SECRET` | 自動 | Oathkeeper header mutator 的共享 secret |
| `SSO_ADMIN_CLIENT_SECRET` | 自動 | Hydra `sso-admin` client 的 secret |
| `TRUSTED_CONSENT_CLIENT_IDS` | 自動（預設空字串） | 允許自動 consent 的 client ID 清單，需要時人工改 |
| `HYDRA_SYSTEM_SECRET_OLD`、`KRATOS_COOKIE_SECRET_OLD`、`KRATOS_CIPHER_SECRET_OLD` | 輪換時自動（dev 從 prod dump 匯入時：從 `prod/sso` 原樣複製） | 舊值清單（JSON array，或單一字串），見 F 節 |
| `SSO_ROTATION_IDS` | 輪換時自動 | 已套用的 rotation id，防止重複輪換；也記錄 dev 的 `sso_dev_reset_id`（同一個 id 只清空一次） |

Secret 值只能進 Secrets Manager。不要貼到 GitHub variables、workflow inputs、Actions log、issue、PR 或本 repository。主機上的 `/data/sso-prod/.env`、`/data/sso-dev/.env` 由 playbook 以 mode `0600` 寫入，所有碰到 secret 值的 Ansible task 都用 `no_log`。

Google 登入（Kratos OIDC）：

新環境沿用**既有**的 Google OAuth client，只為它新增第二個 client secret（負責人決定，不另建 client）：

1. Google Cloud Console → **APIs & Services** → **Credentials** → **OAuth 2.0 Client IDs** → 開啟目前 SSO 使用的 client。
2. **Authorized redirect URIs** 加上 dev 的 `https://sso-dev.coseeing.org/kratos/self-service/methods/oidc/callback/google`。prod 的 `https://sso.coseeing.org/kratos/self-service/methods/oidc/callback/google` 舊環境已在用，保留不動。儲存。
3. 在 **Client secrets** 按 **Add secret**（一個 client 最多兩個 secret）。新 secret 只會完整顯示一次，直接複製。
4. 在 Secrets Manager 的 `prod/sso` 與 `dev/sso` 都填入：`KRATOS_GOOGLE_CLIENT_ID` 為這個 client 的 ID（與舊環境相同），`KRATOS_GOOGLE_CLIENT_SECRET` 為步驟 3 的新 secret。
5. OAuth consent screen 若在 testing 狀態，測試帳號要加進 test users。

**警告：舊 prod 下線前，絕對不要「重設」或刪除舊的 client secret。** 舊環境仍用它登入 Google，重設或刪除會讓舊環境的 Google 登入立刻失效。舊 prod 下線（D.8 確認期結束、不再需要回退）後，才在同一頁刪除舊 secret；它曾提交在 SSO repo 的 `.env`，必須刪除。

寄信（Kratos courier，Gmail SMTP）：

- compose 組成 `smtp://${KRATOS_GMAIL_ADDRESS}:${KRATOS_GMAIL_APP_PASSWORD}@smtp.gmail.com:587/?starttls=true`，寄件人名稱 `SSO`。只有 `sso-kratos-prod`／`sso-kratos-dev` 帶 `--watch-courier`，信只寄一次。
- **dev 從 prod dump 匯入時（`SSO_DEV_FROM_DUMP=true`），預設不寄真信**：playbook 在 `sso-dev` network 內多跑一個 `sso-mailpit-dev`（mailpit，只收不轉寄，不接 `entry`、不開主機 port），Kratos 的 SMTP 改成 `smtp://sso-mailpit-dev:1025/?disable_starttls=true`。dump 裡 prod 尚未寄出的信、dev 上的驗證信與復原信都只會進 mailpit。讀信方式見 C.4。只有把 GitHub variable `SSO_DEV_SEND_MAIL` 設成 `true` 才會改回 Gmail 寄真信（不建議：收件人是 prod 的真實使用者）。
- Gmail 帳號要開兩步驟驗證才能建立 app password。每個環境建立自己的一組（同帳號可有多組，新增不影響舊環境）；舊 `.env` 裡外洩的那組等舊環境下線、SSO#18 合併後再撤銷。
- app password 是 16 個英文字母，不需 URL encode；改用其他 SMTP 帳密時，含 `@`、`:`、`/` 的值要先 URL encode。
- prod 與空 database 的 dev（C.6）沒有 mail sink，驗證信、復原信都會真的寄出。

Database 備註：

- RDS database 以 `utf8mb4_0900_ai_ci` 建立；舊本機 `db/initdb.sh` 用 `utf8mb4_unicode_ci`。`mysqldump --databases` 產生的是 `CREATE DATABASE IF NOT EXISTS`，database 已由 playbook 建立時不會改變，各 table 保留 dump 裡自己的 collation。匯入 dev 時 database 名稱不同（`kratos_dev`、`hydra_dev`），做法見 C.3。
- DSN 帶 `max_conns=20&max_idle_conns=4`。舊 `.env` 的 `parseTime=true&multiStatements=true` 由 Ory 自行補上，不需要寫在 DSN。

### 4. 設定 GitHub OIDC 與 variables

在 `coseeing/SSO` repository 設定 Actions variables：

- `AWS_ACCOUNT_ID=622913514517`
- `AWS_REGION=ap-northeast-1`
- `AWS_GITHUB_ACTION_ROLE=<OIDC role ARN>`

OIDC role 的 trust policy 必須信任 GitHub OIDC provider，並將 subject 限制到 `coseeing/SSO`（例如 `repo:coseeing/SSO:*`，可再縮小到實際允許的 branch/environment）。該 role 只需登入 ECR 並 push 上述五個 repositories。

注意：

- `workflow_dispatch` workflow 必須存在於預設分支（`master`）才會出現在 Actions 頁面。
- 在 SSO#18 合併前，`master` 的 `.gitignore` 仍忽略整個 `.github/`；已追蹤的 workflow 檔修改照常提交，新增檔案要 `git add -f`。推送修改 `.github/workflows/` 的 commit 時，`gh` token 需要 `workflow` scope（`gh auth refresh -s workflow`）。
- 輸入：`target_env` 選 `dev` 或 `prod`；`build_target` 選 `all` 或單一映像。

devops repository 的 GitHub Environment `a11y-village-production` 另需既有的 `AWS_GITHUB_ACTION_ROLE` secret 與 `EC2_SSH_KEY` secret。不要把 SSH private key 改成 repository variable。

### 5. 確認 Traefik、DNS 與 Cloudflare

- 主機必須已存在 `/data/entry/entry/traefik.yml` 與 Docker network `entry`。SSO playbook 會在任何安裝或寫檔前檢查 Traefik；不存在會停止。certresolver：prod 使用 `sso--sso`，dev 使用 `sso-dev`；resolver 不存在時 playbook 會加進 `traefik.yml` 並重啟 Traefik。resolver 只是 Traefik 靜態設定裡的憑證儲存，不是路由。
- 在 Cloudflare 建立 `sso-dev` 的 A 記錄（`sso-dev.coseeing.org`），指向 `coseeing-instance` 的 Elastic IP，**Proxied**（橘色雲）。
- `sso.coseeing.org` 目前指向**舊 prod 主機**（另一台機器）。切換時才在 Cloudflare 把它改指向 `coseeing-instance`（D.7）；在那之前，新 prod 只能在主機上用 `--resolve` 驗證（D.6）。
- **TLS 由 Cloudflare 負責，SSO 的 hostname 只能有一層子網域**：
  - Cloudflare 免費的 Universal SSL 只涵蓋 `coseeing.org` 與 `*.coseeing.org`（一層）。`sso.dev.coseeing.org` 這種兩層的名稱在 Cloudflare 沒有 edge 憑證，TLS handshake 在 Cloudflare 就失敗，所以 dev 用 `sso-dev.coseeing.org`。不要再建立或使用 `sso.dev.coseeing.org`。
  - `coseeing-instance` 的 security group（`launch-wizard-1`）的 80/443 只開給 Cloudflare 的 IP，所以 SSO 的記錄一定要 **Proxied**，不能切成 DNS only（切了就連不到主機）。
  - 因此 Traefik 的 ACME resolver（`sso--sso`、`sso-dev`，TLS-ALPN challenge）**拿不到 Let's Encrypt 憑證**：proxied 時 Let's Encrypt 連到的是 Cloudflare edge，challenge 到不了 Traefik；DNS only 又被 security group 擋掉。這是預期的，不影響部署：Traefik 只在 log 記錄申請失敗並定期重試，router 照常運作，改用 Traefik 的預設自簽憑證；playbook 的健康檢查都在 Docker network 內，不經過 TLS。resolver label 保留，日後改用 DNS-01 或 origin 憑證時不必改 playbook。
  - Cloudflare zone 的 **SSL/TLS 加密模式必須是 Full**：Cloudflare 以 TLS 連 origin 但不驗證憑證，Traefik 的自簽憑證可以用。**Full (strict)** 會驗證 origin 憑證，目前的設定會得到 Cloudflare 526 錯誤；要改 strict，得先給 Traefik 有效的 origin 憑證（例如 Cloudflare Origin CA 憑證，或 DNS-01 challenge 的 resolver），見 I 節。使用者看到的永遠是 Cloudflare 的 edge 憑證，所以瀏覽器不會出現憑證警告。
- **名稱隔離**：新 stack 的每個名稱都帶 `-prod`／`-dev`，與舊 SSO stack（SSO repo 的 compose）的名稱不同。舊 prod 不在這台主機上，但這個隔離保留，避免任何人在這台主機上啟動舊式 compose 時互相干擾：

  | 項目 | 舊式 SSO stack（SSO repo 的 compose） | 新 prod | 新 dev |
  | --- | --- | --- | --- |
  | Compose project／目錄 | `sso` | `sso-prod`、`/data/sso-prod` | `sso-dev`、`/data/sso-dev` |
  | 內部 Docker network | `sso` | `sso-prod` | `sso-dev` |
  | Container | 未指定 `container_name`（`sso-<服務>-1`） | `sso-<服務>-prod` | `sso-<服務>-dev` |
  | Traefik router／service／middleware | `hydra-public--sso`、`center--sso`、`strip-kratos-public-prefix`… | `sso-service-prod--<名稱>` | `sso-service-dev--<名稱>` |
  | Host rule | `sso.coseeing.org` | `sso.coseeing.org` | `sso-dev.coseeing.org` |

  安全網：playbook 每次部署前仍會用 `docker ps` 找出「這台主機上其他 compose project 中、label 含 ``Host(`<domain>`)`` 且正在執行」的 container。只要找到，新 stack 的所有 container 都以 `traefik.enable=false` 部署（不對外回應，內部 health check 照常），並在 log 列出那些 container。舊 prod 在另一台主機，正常情況下不會找到任何 container，新 stack 直接掛上 router。

## B. 日常部署

每次部署必須先更新映像檔，再執行 Ansible；只跑第二段可能重啟舊映像檔。

1. 到 `coseeing/SSO` → **Actions** → **upload-to-ecr** → **Run workflow**。
2. `target_env` 選 `dev` 或 `prod`；`build_target` 通常選 `all`。
3. 確認五個預期的 `<repository>:<target_env>` 已成功 push。
4. 到 `coseeing/devops` → **Actions** → **Run Ansible** → **Run workflow**。
5. `deploy_type` 選 `sso`，`deploy_site` 必須與 `target_env` 相同，`stack_name` 通常填 `coseeing-stack-v2`。`sso_rotate` 保持 `none`，`sso_dev_reset_id` 保持空白。
6. workflow 完成後檢查對應目錄：prod 為 `/data/sso-prod`、dev 為 `/data/sso-dev`。

每次執行依序做下列事，任何一步已完成就跳過：

| 步驟 | 做什麼 | 冪等方式 |
| --- | --- | --- |
| Preflight（唯讀） | 檢查輪換與 reset 參數；prod 檢查三個加密 secret 存在且 `KRATOS_CIPHER_SECRET` 為 32 字元；dev 從 dump 匯入時檢查 `dev/sso` 的三個加密 secret 與 `_OLD` 清單和 `prod/sso` 完全相同；dev 沒開 dump 模式卻帶有 prod 的加密 secret 時停止（避免對真實使用者寄信） | 不寫入任何東西；不符就在任何變更之前停止 |
| Traefik 檢查 | 確認 `traefik.yml` 存在 | 唯讀 |
| RDS 預檢 | 讀 RDS-managed 管理帳號、主機安裝 `python3-pymysql`、查哪些 SSO MySQL 帳號已存在 | 唯讀查詢；apt `state: present` |
| Secret 補齊 | secret 不存在就建立；只新增缺少的 key | 已有值的 key 一律不動；只為「還不存在的 MySQL 帳號」產生 DSN；prod 與 dump 模式的 dev 永遠不產生加密 secret |
| dev 清空（只在填了 `sso_dev_reset_id` 時） | 停止 dev stack，`DROP DATABASE` `hydra_dev`、`kratos_dev` | id 記在 `dev/sso`，同一個 id 只執行一次；只接受 dev，名單寫死為 `hydra_dev`、`kratos_dev` |
| Database／帳號 | 建立 `hydra{,_dev}`、`kratos{,_dev}`（utf8mb4／utf8mb4_0900_ai_ci）與 `sso_{hydra,kratos}_{prod,dev}@'%'`，各自只有自己 database 的 `ALL` | `mysql_db state=present` 只建不改；帳號已存在就完全不碰（`update_password: on_create`） |
| 暫停點 | prod，以及 dump 模式的 dev：兩個 database 若沒有任何 table 就停止 | 匯入 dump 後自然通過 |
| dev dump 清除（dump 模式、匯入後第一次） | 服務啟動前清掉 prod 複製來的 session、flow、code、token（C.4） | 依最近的 reset id 記在 `dev/sso`，每次匯入只做一次；名單寫死在 `hydra_dev`、`kratos_dev` |
| 完整性檢查 | 所有必要 key 都在才繼續；列出缺少的 key 名稱 | 唯讀 |
| 是否對外 | 有其他執行中的 stack 也路由同一個 Host 時，新 stack 不掛 Traefik router（A.5） | 每次依當下狀態決定 |
| 部署 | 寫 `.env`／compose、拉映像、`docker compose up`（含兩個 migrate container；dump 模式的 dev 另有 `sso-mailpit-dev`） | 與先前相同 |
| Hydra admin client | `sso-admin`（`client_credentials`、scope `sso.admin`、audience `https://sso.coseeing.org/admin`）不存在才建立；dump 模式的 dev 若 dump 帶來的 `sso-admin` 不接受 `dev/sso` 的 secret，就把它改成 dev 的 secret | 先 GET；404 才 POST，已存在就不動（dev dump 模式：先試拿 token，拿得到就不動） |
| 健康檢查 | 在環境自己的 Docker network 內檢查 Hydra admin ready、Kratos ready、Hydra discovery 的 issuer 是 `https://<domain>` | 唯讀；DNS 生效前也能跑 |

如果 MySQL 帳號已存在、但 secret 裡沒有對應 DSN，playbook 不會產生新密碼（帳號密碼未知），會停下並要求人工填入該 DSN。

prod 的內部 network 為 `sso-prod`，container 為 `sso-hydra-prod`、`sso-hydra-admin-prod`、`sso-kratos-prod`、`sso-kratos-admin-prod`、`sso-kratos-schemas-prod`、`sso-oathkeeper-prod`、`sso-center-prod`；dev 為 `sso-dev` 與加上 `-dev` 的同名 container。兩套環境與舊 stack 都不得互連。

Hydra 與 Kratos 的 public、admin API 分開跑：`sso-hydra-*`／`sso-kratos-*` 只提供 public API 並接 `entry`；`sso-hydra-admin-*`／`sso-kratos-admin-*` 只提供 admin API，只接 `sso-prod`／`sso-dev`。外部要用 admin API 只能經 `sso-oathkeeper-*`：`https://<domain>/hydra/admin/...`、`https://<domain>/kratos/admin/...`，需要帶 `sso.admin` scope、audience 為 `https://sso.coseeing.org/admin` 的 Hydra access token。這個 token 用 `sso-admin` client（client ID `sso-admin`，secret 為該環境的 `SSO_ADMIN_CLIENT_SECRET`）以 client_credentials 取得（`-u sso-admin` 會互動詢問 secret，不要把 secret 寫在命令列）：

```bash
curl -u sso-admin \
  -d grant_type=client_credentials -d scope=sso.admin \
  --data-urlencode audience=https://sso.coseeing.org/admin \
  https://<domain>/oauth2/token
```

prod 與 dev 的 token 不能互用：Oathkeeper 只信任該環境自己的 issuer 與 JWKS。

## C. dev 首次部署：從 prod dump 匯入

dev 的資料來自 prod 的 mysqldump（只有 `kratos`、`hydra`），匯入 dev 的 `kratos_dev`、`hydra_dev`。這是負責人的決定，代價如下，做之前要接受：

- dev 有 prod 的真實使用者資料（email、密碼雜湊、2FA、Google 連結）。能進 dev 主機或 `hydra_dev`／`kratos_dev` 的人都看得到。
- dev 必須使用與 prod **完全相同**的 `HYDRA_SYSTEM_SECRET`、`KRATOS_COOKIE_SECRET`、`KRATOS_CIPHER_SECRET`（含 `_OLD` 清單），否則 Hydra 解不開 JWKs，Kratos 解不開 OIDC token。拿到 dev 這三個值的人等於拿到 prod 的。
- dev 的 Hydra 用 prod 的 JWK 私鑰簽 token，只是 issuer 不同（`https://sso-dev.coseeing.org`）。接 SSO 的服務一定要驗證 `iss`，否則會把 dev 簽的 token 當成 prod 的。dump 裡 prod 的 Kratos session 與 Hydra token 在同一組 secret 下對 dev 也有效，所以 playbook 在匯入後第一次部署時會自動清掉它們（C.4）。
- 之後 prod 每次輪換加密 secret，都要把新值同步到 `dev/sso`（F.4），否則 dev 的下一次部署會在 preflight 停下。

playbook 的保護：

- `SSO_DEV_FROM_DUMP=true` 時，dev 絕不自動產生這三個加密 secret；preflight 唯讀比對 `dev/sso` 與 `prod/sso`，不同就在任何變更前停下並列出 key 名稱（不印值）。
- 信一律進 `sso-mailpit-dev`，不寄給真人（A.3）；要寄真信必須另外設 `SSO_DEV_SEND_MAIL=true`。
- 如果 `dev/sso` 帶有 prod 的加密 secret、`SSO_DEV_FROM_DUMP` 卻不是 `true`（例如有人刪了 variable），preflight 會停下，不會改回用 Gmail 對真實使用者寄信。
- dev 上不能跑 `hydra-system`、`kratos-cookie`、`kratos-cipher`、`drop-old-kratos-cookie` 輪換：先輪換 prod，再複製到 dev。
- 匯入後第一次部署、服務啟動前，自動清掉從 prod 複製來的登入 session、self-service flow、一次性 code／token 與 OAuth token，每次匯入只做一次（C.4）。

dump 檔在別的地方產生（由能存取舊 prod database 的人），再以加密方式傳到 `coseeing-instance`（它能連到 RDS）匯入。目前負責人手上已有一份舊 prod 的 dump，**dev 用它就可以**；prod 切換則必須在維護窗口重新 dump（D.4）。這份 dump 是兩個檔、每個 database 一個、沒有用 `--databases`（mysqldump 8.0.43，來源 MySQL 8.0.43，2026-10-16）：`kratos` 26 個 table、`hydra` 16 個 table，含 `DROP TABLE IF EXISTS`，沒有 `GTID_PURGED`、`SQL_LOG_BIN`、`DEFINER`。兩者的 `schema_migration` 已在 v26.2.0 的最新版本（kratos `20260114175904000000`、hydra `20251202130532000001`），所以匯入後的 migration 應該不會做任何事。下面以這種形式為主，`--databases` 的單一檔案列為第二種情況。

### C.1 準備（一次）

1. 完成 A 節（ECR、IAM、DNS），並確認 `prod/sso` 已有三個加密 secret（D.1）。
2. devops repository → **Settings** → **Secrets and variables** → **Actions** → **Variables** → **New repository variable**：`SSO_DEV_FROM_DUMP` = `true`。不要建立 `SSO_DEV_SEND_MAIL`（不存在或不是 `true` 就不寄真信）。這是持續性的設定，之後每次 dev 部署都沿用，所以平常的 dev 部署不需要記得勾什麼。
3. Secrets Manager → `dev/sso`（不存在就先建立 Plaintext JSON；第一次執行時 playbook 也會建立）：
   - 把 `prod/sso` 的 `HYDRA_SYSTEM_SECRET`、`KRATOS_COOKIE_SECRET`、`KRATOS_CIPHER_SECRET` **原樣複製**過來，覆蓋 `dev/sso` 先前自動產生的值。
   - `prod/sso` 有 `HYDRA_SYSTEM_SECRET_OLD`、`KRATOS_COOKIE_SECRET_OLD`、`KRATOS_CIPHER_SECRET_OLD` 的，也原樣複製；`prod/sso` 沒有的 `_OLD` key，從 `dev/sso` 刪掉。
   - A.3 的四個 Google/Gmail key（dev 的 Gmail key 仍為必填，但在 mailpit 模式下不會被使用）。
   - 其他 key（DSN、`OATHKEEPER_SHARED_SECRET`、`SSO_ADMIN_CLIENT_SECRET`）保留 dev 自己的，不要從 prod 複製。
4. SSO repo 跑 `upload-to-ecr`：`target_env=dev`、`build_target=all`。

### C.2 清空 dev 的 database（`hydra_dev`、`kratos_dev`）

先前失敗的 dev 部署在 `hydra_dev`／`kratos_dev` 留下做到一半的 migration，匯入前必須清空。**只清 `hydra_dev`、`kratos_dev`，絕不碰 prod 的 `hydra`、`kratos`。**

建議用 playbook（三重防護：workflow 只接受 `deploy_site=dev`；playbook 確認環境、secret 名稱、目錄與 DSN 都是 dev；要 drop 的名單寫死為 `hydra_dev`、`kratos_dev`，`sso_secret` 模組也拒絕在 dev 以外記錄這個動作）：

1. `Run Ansible`：`deploy_type=sso`、`deploy_site=dev`、`sso_rotate=none`、`sso_dev_reset_id=dev-db-reset-<日期>`（每次清空用一個新 id）。
2. 這次執行會：通過 preflight → 把 id 記進 `dev/sso` → `docker compose stop` dev stack → `DROP DATABASE hydra_dev`、`kratos_dev` → 重新建立空的 database（MySQL 帳號與權限保留）→ 在**暫停點**停下（database 沒有 table）。這個 workflow 失敗是預期的。
3. 同一個 id 重跑（例如按 **Re-run jobs**）不會再清空，所以匯入 dump 之後重跑也不會把資料刪掉。

手動做法（playbook 無法使用時）。在 `coseeing-instance` 上，用 C.3 建立的 `rds-admin.cnf`，database 名稱逐字輸入：

```bash
cd /data/sso-dev && docker compose stop      # 目錄不存在就跳過
cd /root/sso-dump
docker run --rm -i -v "$PWD/rds-admin.cnf:/rds.cnf:ro" mysql:8.4 \
  mysql --defaults-extra-file=/rds.cnf -e "SHOW DATABASES LIKE '%\_dev'"
docker run --rm -i -v "$PWD/rds-admin.cnf:/rds.cnf:ro" mysql:8.4 \
  mysql --defaults-extra-file=/rds.cnf -e 'DROP DATABASE IF EXISTS `hydra_dev`; DROP DATABASE IF EXISTS `kratos_dev`;'
```

然後跑一次 `Run Ansible`（`deploy_site=dev`，`sso_dev_reset_id` 空白），它會重建空 database 並停在暫停點。注意：手動清空不會產生新的 reset id，匯入後的 session 清除以「最近一次 reset id」判斷是否做過；第一次（從沒用 playbook 清空過）會以 `initial-restore` 執行，之後的手動清空＋匯入**不會**自動清除 session。所以重新匯入時請用 playbook 的 `sso_dev_reset_id`。

### C.3 檢查 dump 格式並改名匯入

以下都在 `coseeing-instance` 上以 root 執行，檔案放在 mode `0700` 的目錄，不得提交 git。mysql client 用 `mysql:8.4` 映像，不需在主機安裝。

1. 把 dump 傳到主機（由持有 dump 的人，用 `scp`／`rsync` over SSH，不要經過 Slack、email 或公開連結），並核對傳送前後的 `sha256sum`：

   ```bash
   sudo -i
   umask 077 && mkdir -p /root/sso-dump && cd /root/sso-dump
   # 例：scp sso-prod-YYYYMMDD.sql.gz ubuntu@<coseeing-instance>:/tmp/ 後再 mv 進來
   sha256sum sso-prod-*.sql*
   ```

   壓縮檔先解壓到新檔：`gunzip -k sso-prod-YYYYMMDD.sql.gz`。

2. 建立 RDS 管理帳號的 option file（密碼不出現在 command line 或 shell history；RDS 會輪換這個密碼，用完就刪）：

   ```bash
   aws secretsmanager get-secret-value --region ap-northeast-1 \
     --secret-id 'rds!db-dcb3e80b-c4ab-4ccd-ba72-e9bcb2917708' \
     --query SecretString --output text | python3 -c '
   import json, sys
   s = json.load(sys.stdin)
   pw = s["password"].replace("\\", "\\\\").replace("\"", "\\\"")
   print("[client]\nhost=coseeing-main.c36wy6akucw9.ap-northeast-1.rds.amazonaws.com\nport=3306")
   print("user=" + s["username"])
   print("password=\"" + pw + "\"")' > rds-admin.cnf
   chmod 600 rds-admin.cnf
   ```

3. 判斷 dump 的形式：

   ```bash
   grep -m5 -nE '^(CREATE DATABASE|USE )' sso-prod-YYYYMMDD.sql
   ```

   兩個檔都要檢查（`grep -m5 -nE '^(CREATE DATABASE|USE )' kratos.sql hydra.sql`）。

   - **沒有輸出**（負責人目前的 dump）：每個 database 各自 dump、沒有 `--databases`（例如 `kratos.sql`、`hydra.sql`）。這種檔案不指定 database，匯入時由命令列決定目標，見步驟 5 的 A。用 `head -20 kratos.sql` 看檔頭的 `-- Host: … Database: kratos`，確認哪個檔是哪個 database，不要對調。
   - **有 ``CREATE DATABASE … `kratos` ``、``USE `kratos`; ``（以及 `hydra`）**：用 `--databases`（或 `--all-databases`）dump 的單一檔案。直接匯入會寫進 prod 的 `kratos`／`hydra`，**一定要先改名**，見步驟 5 的 B。
   - 出現 `kratos`、`hydra` 以外的 database（特別是 `mysql`、`sys`）：停止，請 dump 的人重做一份只含 `kratos`、`hydra` 的。

   `mysql --one-database kratos_dev` 不能用來改名：它只執行預設 database 是 `kratos_dev` 時的語句，遇到檔案裡的 `USE kratos` 就會略過全部內容。

4. 其他檢查（任何一項有輸出，先處理再匯入）：

   ```bash
   for F in kratos.sql hydra.sql; do   # 單一檔案時改成那個檔名
     grep -nE 'DEFINER=|CREATE (TRIGGER|PROCEDURE|FUNCTION|EVENT)' "$F" | head   # Ory 不用這些；有就先問清楚
     grep -nE '^SET @@(GLOBAL\.GTID_PURGED|SESSION\.SQL_LOG_BIN)' "$F" | head     # 來源有開 GTID 時才有
   done
   ```

   有 `GTID_PURGED`／`SQL_LOG_BIN` 行時，RDS 管理帳號無法執行它們，產生不含這些行的新檔再用新檔：

   ```bash
   sed -E '/^SET @@(GLOBAL\.GTID_PURGED|SESSION\.SQL_LOG_BIN)/d' "$F" > "${F%.sql}-nogtid.sql"
   ```

5. 匯入（先確認 C.2 已清空並停在暫停點）。

   **A. 每個 database 各一個檔、沒有 `CREATE DATABASE`／`USE`（負責人目前的 dump）**：用命令列指定目標 database。檔案裡的 `DROP TABLE IF EXISTS` 只作用在命令列指定的 database。

   ```bash
   docker run --rm -i -v "$PWD/rds-admin.cnf:/rds.cnf:ro" mysql:8.4 \
     mysql --defaults-extra-file=/rds.cnf kratos_dev < kratos.sql
   docker run --rm -i -v "$PWD/rds-admin.cnf:/rds.cnf:ro" mysql:8.4 \
     mysql --defaults-extra-file=/rds.cnf hydra_dev < hydra.sql
   ```

   **B. 用 `--databases` dump 的單一檔案**：不要改原檔，用 `sed` 產生新檔：刪掉 `CREATE DATABASE` 行（database 已由 playbook 建立），把 `USE` 改成 `_dev`。

   ```bash
   F=sso-prod-YYYYMMDD.sql
   sed -E \
     -e '/^CREATE DATABASE /d' \
     -e 's/^USE `(kratos|hydra)`;$/USE `\1_dev`;/' \
     "$F" > sso-dev-restore.sql
   grep -nE '^(CREATE DATABASE|USE )' sso-dev-restore.sql   # 必須只有 USE `kratos_dev`; 與 USE `hydra_dev`;
   grep -cE '`(kratos|hydra)`\.' sso-dev-restore.sql        # 必須是 0（沒有帶 database 名稱的 table 參照）
   docker run --rm -i -v "$PWD/rds-admin.cnf:/rds.cnf:ro" mysql:8.4 \
     mysql --defaults-extra-file=/rds.cnf < sso-dev-restore.sql
   ```

   B 的匯入命令**不要**加 database 參數，目標完全由改過的 `USE` 決定；兩個 `grep` 的結果不符就不要匯入。

6. 確認資料進了 dev、沒有碰到 prod：

   ```bash
   docker run --rm -i -v "$PWD/rds-admin.cnf:/rds.cnf:ro" mysql:8.4 \
     mysql --defaults-extra-file=/rds.cnf -e "SELECT table_schema, COUNT(*) AS tables FROM information_schema.tables WHERE table_schema IN ('hydra_dev','kratos_dev','hydra','kratos') GROUP BY table_schema"
   ```

   `hydra_dev`、`kratos_dev` 的 table 數要和 dump 相同（目前的 dump：`kratos_dev` 26、`hydra_dev` 16）；`hydra`、`kratos` 的數量要和匯入前一樣（prod 切換前通常是 0 或不存在）。

7. 刪除 `rds-admin.cnf` 與改名後的檔案（`shred -u rds-admin.cnf sso-dev-restore.sql`）；原始 dump 依負責人的保存規則加密保存或刪除。

### C.4 部署

1. `Run Ansible`：`deploy_type=sso`、`deploy_site=dev`，`sso_dev_reset_id` **空白**。暫停點通過後：
   - **清除從 prod 複製來的 session 與 token**（服務啟動前，只動 `hydra_dev`、`kratos_dev`）。清掉的 table（Kratos／Hydra v26.2.0 schema）：
     - `kratos_dev`：`sessions`、`session_devices`、`session_token_exchanges`、`continuity_containers`、`selfservice_login_flows`、`selfservice_registration_flows`、`selfservice_recovery_flows`、`selfservice_settings_flows`、`selfservice_verification_flows`、`selfservice_errors`、`identity_login_codes`、`identity_registration_codes`、`identity_recovery_codes`、`identity_recovery_tokens`、`identity_verification_codes`、`identity_verification_tokens`。
     - `hydra_dev`：`hydra_oauth2_access`、`hydra_oauth2_refresh`、`hydra_oauth2_code`、`hydra_oauth2_oidc`、`hydra_oauth2_pkce`、`hydra_oauth2_device_auth_codes`、`hydra_oauth2_logout_request`、`hydra_oauth2_authentication_session`，以及 `hydra_oauth2_flow` 中**沒有**記住 consent 的列（`consent_remember` 不為 1）。
     - 保留：identities、credentials、verifiable／recovery addresses、courier messages（只會送進 mailpit）、Hydra clients、JWKs、記住的 consent、pairwise subject 對照（`hydra_oauth2_obfuscated_authentication_session`）、trusted JWT bearer issuers、JTI blacklist。
     - 每次匯入只清一次：以最近一次 `sso_dev_reset_id`（從沒用 playbook 清空過則為 `initial-restore`）為 id 記進 `dev/sso` 的 `SSO_ROTATION_IDS`（`dev-dump-cleanup`），之後重跑不會刪掉在 dev 上新建立的 session。dump 裡沒有的 table 會略過。
   - migrate containers 把 dump 的 schema 升到目前版本，服務啟動；dump 帶來的 `sso-admin` client 會改成 `dev/sso` 的 `SSO_ADMIN_CLIENT_SECRET`（不影響 prod）。
   - 結果：prod 的使用者在 dev 上要重新登入；記住過的 consent 仍有效。
2. 讀信（驗證信、復原信都在 mailpit，不會寄出）：

   ```bash
   docker run --rm --network sso-dev curlimages/curl:8.7.1 -s \
     'http://sso-mailpit-dev:8025/api/v1/messages?limit=10'
   docker run --rm --network sso-dev curlimages/curl:8.7.1 -s \
     http://sso-mailpit-dev:8025/api/v1/message/latest
   ```

   要用網頁介面：在主機上查 IP（`docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' sso-mailpit-dev`），再從自己的電腦 `ssh -L 8025:<該 IP>:8025 <主機>`，開 `http://localhost:8025`。mailpit 只保留最近 1000 封。

### C.5 把 a11yvillage client 指向 dev

dump 帶來的是 prod 的 Hydra clients，redirect URI 指向 prod 的網站。a11yvillage 是 public client（`token_endpoint_auth_method: none`，沒有 client secret）；若 prod 的設定其實是 confidential client，dev 上的 client secret 就是 prod 的那一個（`PUT` 沒帶 `client_secret` 時 Hydra 保留原本的 secret）。

1. 先看目前設定（不需要 token，只在 `sso-dev` network 內）：

   ```bash
   docker run --rm --network sso-dev curlimages/curl:8.7.1 -s \
     http://sso-hydra-admin-dev:4445/admin/clients/a11yvillage
   ```

2. `redirect_uris`、`post_logout_redirect_uris`、`allowed_cors_origins` 沒有 `https://admin-a11yvillage-dev.coseeing.org` 時，在主機上 clone 一份 SSO repo（只為了用 `scripts/`），用 `scripts/update-hydra-client.sh` 覆蓋整份設定。腳本內的 JSON 寫死 a11yvillage，已同時包含 dev、prod 與 localhost 的 URI：

   ```bash
   cd /path/to/SSO
   CLIENT_ID=a11yvillage \
   HYDRA_DOCKER_NETWORK=sso-dev \
   HYDRA_ADMIN_URL=http://sso-hydra-admin-dev:4445 \
   sh scripts/update-hydra-client.sh
   ```

3. a11yvillage dev 的 SSO 設定要指向 `https://sso-dev.coseeing.org`（issuer 與 JWKS），然後完成一次登入與 callback。
4. dump 裡其他 client 仍指向 prod 的網站；需要在 dev 測試時同樣用 `PUT` 改。每次重新匯入 dump 後都要重做 C.5。

之後要改 a11yvillage 的 redirect URI、CORS 等設定，用同一個腳本；新 prod 用 `HYDRA_DOCKER_NETWORK=sso-prod`、`HYDRA_ADMIN_URL=http://sso-hydra-admin-prod:4445`。

最後依 E 節完成驗證清單。

### C.6 另一種做法：空 database 的 dev

不要真實資料時：不設 `SSO_DEV_FROM_DUMP`（或設成 `false`），`dev/sso` 的三個加密 secret 由 playbook 自動產生，migration 建立空 schema，信用 dev 自己的 Gmail 真的寄出。若 dev 先前用過 dump 模式，要先回到乾淨狀態：用新的 `sso_dev_reset_id` 清空 database，並從 `dev/sso` 刪掉三個加密 secret 與其 `_OLD`（否則 preflight 會因為 dev 帶有 prod 的 secret 而停下），再跑 `Run Ansible`。a11yvillage client 要另外建立：用 SSO repo 的 `scripts/export-hydra-client.py` 從 prod 匯出、`scripts/import-hydra-client.py` 匯入 dev（`HYDRA_DOCKER_NETWORK=sso-dev`、`HYDRA_ADMIN_URL=http://sso-hydra-admin-dev:4445`），JSON 存在 mode `0600` 的暫存目錄，用完刪除。

### C.7 dev 網域改名（`sso.dev.coseeing.org` → `sso-dev.coseeing.org`）

dev 原本用 `sso.dev.coseeing.org`，但它沒有 Cloudflare edge 憑證（A.5），所以改成 `sso-dev.coseeing.org`。已經照 C.1–C.5 部署過的 dev 只需要：

1. Cloudflare：建立 `sso-dev` 的 A 記錄（Proxied，A.5），刪除 `sso.dev` 的記錄。
2. Google Cloud Console：在 SSO 使用的 OAuth client 的 **Authorized redirect URIs** 加上 `https://sso-dev.coseeing.org/kratos/self-service/methods/oidc/callback/google`，刪除 `https://sso.dev.coseeing.org/...` 那一筆（A.3）。
3. 重跑 `Run Ansible`：`deploy_type=sso`、`deploy_site=dev`，`sso_dev_reset_id` **留空**。playbook 依 `domain.json` 重寫 `/data/sso-dev/.env` 的 `SSO_PUBLIC_HOST`／`SSO_PUBLIC_ORIGIN`，Traefik 的 Host rule、Hydra 的 issuer 與登入／consent 網址、Kratos 的 base URL、cookie domain、allowed return URLs 與 CORS、Oathkeeper 的 JWKS／trusted issuer 都由這兩個值產生，compose 會重建受影響的 container。
4. 依 E 節以 `https://sso-dev.coseeing.org` 驗證；a11yvillage dev 的 SSO 設定改成 `https://sso-dev.coseeing.org`（C.5 步驟 3）。

不需要：重新匯入 dump、清空 database、改 `dev/sso` 的任何 secret、改 a11yvillage client。原因：

- dump 來自 prod，資料裡沒有 dev 的網域。dev 執行期間寫進 database 的、帶舊網域的東西只有短期資料（self-service flow、login／consent request、寄信紀錄、session），會過期，不影響新網域。
- issuer 改成 `https://sso-dev.coseeing.org` 後，Hydra 的 discovery 與新簽的 token 都用新 issuer；先前以舊 issuer 簽的 token 不再被驗證 `iss` 的服務接受，重新登入即可。JWK 與加密 secret 不變。
- Kratos 的 cookie 綁在舊 hostname，瀏覽器不會送到新 hostname；使用者在新網域重新登入，Kratos 會發新的 cookie。
- a11yvillage client 的 `redirect_uris`、`post_logout_redirect_uris`、`allowed_cors_origins` 指向 a11yvillage 的網站，不是 SSO 的網域，所以不用改。

## D. prod 切換

舊 prod 在另一台主機上，devops 無法操作它；步驟 4 由能操作舊主機的人執行。切換的本質是：舊站停止寫入 → 新的 dump 匯入 RDS → 新 prod 在 `coseeing-instance` 上啟動並驗證 → 把 `sso.coseeing.org` 的 DNS 改指向 `coseeing-instance`。回退就是把 DNS 指回去。

1. **加密 secret（人工，必須先做）**：在 Secrets Manager 建立 `prod/sso`（Plaintext JSON），填入舊 prod 實際使用的 `HYDRA_SYSTEM_SECRET`、`KRATOS_COOKIE_SECRET`、`KRATOS_CIPHER_SECRET`（負責人已知道這三個值），以及 A.3 的四個 Google/Gmail key。prod 永遠不會自動產生這三個加密 secret；缺任何一個或 `KRATOS_CIPHER_SECRET` 不是 32 字元，playbook 會在第一個步驟、任何變更之前停止。不要用 workflow input 傳這些值（input 會出現在 Actions UI 與 log）。dev 從 dump 匯入時要原樣複製同一組值（C.1）。
2. 在 SSO repo 執行 `upload-to-ecr`：`target_env=prod`、`build_target=all`。
3. **準備（可在維護窗口前）**：
   - 執行 `Run Ansible`：`deploy_type=sso`、`deploy_site=prod`。它會補上 `OATHKEEPER_SHARED_SECRET`、`SSO_ADMIN_CLIENT_SECRET`、DSN，在 RDS 建立 `hydra`、`kratos` 與 `sso_hydra_prod`、`sso_kratos_prod`，然後在**暫停點**停止：`hydra`／`kratos` 還沒有 table，什麼都沒部署。這個 workflow 失敗是預期的。
   - `sso.coseeing.org` 若在 Cloudflare 是 DNS only，先把 TTL 調低（例如 60 秒）並等舊 TTL 過期，切換與回退才會快速生效；若是 proxied，改 origin 立即生效。
   - 和舊主機負責人約好維護窗口與步驟 4 的分工。
4. **舊站維護與新的 dump（維護窗口）**：負責人手上既有的 dump 只能給 dev 用；prod 必須在維護窗口重新 dump，否則窗口前寫入的資料會遺失。
   - 由舊主機負責人讓舊站停止寫入（停止舊 stack 或切到維護頁；`docker compose stop`，不要 `down`，保留 container 以便回退）。此刻起到步驟 7 完成前，`sso.coseeing.org` 無法登入，這就是維護窗口。
   - 舊主機負責人建立一致性 dump，**只包含 `kratos` 與 `hydra`**，不可包含 `mysql` 系統 database。使用互動式密碼或受控 login path，不要把密碼放在 command line：

     ```bash
     mysqldump --single-transaction --routines --triggers --set-gtid-purged=OFF \
       --databases kratos hydra > sso-prod-YYYYMMDD.sql
     sha256sum sso-prod-YYYYMMDD.sql
     ```

     （舊版 mysqldump 或 MariaDB 不認得 `--set-gtid-purged` 時拿掉它。）
   - 以 SSH（`scp`／`rsync`）傳到 `coseeing-instance` 的 `/root/sso-dump`（mode `0700`），核對 `sha256sum`，並另外加密保存一份。
   - 依 C.3 步驟 2–4 建立 `rds-admin.cnf`、確認 dump 格式與內容。prod 的 database 名稱和 dump 相同，**不需要改名**：`--databases` 的檔案直接 `mysql --defaults-extra-file=/rds.cnf < sso-prod-YYYYMMDD.sql`（`CREATE DATABASE IF NOT EXISTS` 不會改變已建立的 database）；每個 database 各一個檔時用 `… kratos < kratos.sql`、`… hydra < hydra.sql`。匯入後用 C.3 步驟 6 的查詢確認 `hydra`、`kratos` 有 table，刪除 `rds-admin.cnf`。
5. **在新主機啟動**：再次執行 `Run Ansible`（`deploy_site=prod`）。暫停點通過後會跑 migration、啟動服務、建立 `sso-admin` client（舊資料裡若已有 `sso-admin` client 則不動它；此時 `SSO_ADMIN_CLIENT_SECRET` 與它不符，跑一次 F 節的 `sso-admin-client` 輪換即可對齊），並在 Docker network 內做健康檢查。舊 prod 在另一台主機，這台沒有其他 container 路由 `sso.coseeing.org`，新 stack 直接掛上 router；log 若出現「deployed dark」，表示這台主機上有其他 container 也路由這個 Host（A.5 的安全網），先查清楚再處理，不要手動改 label。
6. **DNS 切換前驗證**：DNS 仍指向舊主機。security group 的 443 只開給 Cloudflare（A.5），從自己電腦直接打 `coseeing-instance` 的 IP 會被擋，所以 SSH 進主機，在主機上用 `--resolve` 打本機的 Traefik。Traefik 回的是自簽的預設憑證（A.5），所以要加 `-k`：

   ```bash
   curl -k --resolve sso.coseeing.org:443:127.0.0.1 https://sso.coseeing.org/kratos/health/ready
   curl -k --resolve sso.coseeing.org:443:127.0.0.1 https://sso.coseeing.org/.well-known/openid-configuration
   curl -k --resolve sso.coseeing.org:443:127.0.0.1 -o /dev/null -w '%{http_code}\n' https://sso.coseeing.org/hydra/admin/clients   # 401
   ```

   要在瀏覽器測登入（既有使用者、2FA、Google 登入、a11yvillage），用 SSH 把本機的 443 轉到主機（`sudo ssh -L 443:127.0.0.1:443 <主機>`），在自己電腦的 hosts 檔加上 `127.0.0.1 sso.coseeing.org`，接受憑證警告後測試，測完移除。不通過就不要切 DNS：舊站恢復寫入即可，什麼都不用回退。
7. **切換 DNS**：在 Cloudflare 把 `sso.coseeing.org` 的 A 記錄改成 `coseeing-instance` 的 IP（Elastic IP），並設成 **Proxied**（security group 只放行 Cloudflare，A.5）。不會有 Let's Encrypt 憑證，也不需要：使用者看到的是 Cloudflare 的 edge 憑證，zone 的 SSL/TLS 模式維持 Full。舊站保持停止寫入，避免使用者被快取的 DNS 帶到舊站寫入資料。
8. 依 E 節在 `https://sso.coseeing.org` 驗證（不加 `-k`，確認 Cloudflare 的憑證有效）。持續觀察 Kratos、Hydra、center 與 Traefik log。
9. 舊主機的 container（已停止）、加密 dump 與切換前備份保留數天。確認期結束、不再回退後，才請舊主機負責人 `docker compose down` 並下線舊主機，然後刪除 Google 舊 client secret（A.3）。
10. 穩定後立即依 F.3 做第一次輪換（舊值已在 git 歷史外洩），並依 F.4 把新值同步到 `dev/sso`。

回退：把 `sso.coseeing.org` 的 DNS 指回舊主機，再由舊主機負責人恢復舊站（`docker compose start`）。

1. 先在新主機 `cd /data/sso-prod && docker compose stop`，避免快取 DNS 的使用者繼續寫進新 prod。
2. 評估切換後是否已有新使用者、2FA 或 OAuth 變更。可接受回到切換前資料，就指回 DNS、恢復舊站；若必須保留新資料，先停機並規劃資料回搬（新 prod 的 RDS → 舊主機），不能讓兩邊 database 同時寫入。
3. 若在步驟 7 之前就決定放棄，DNS 從未改過，只要舊站恢復寫入即可。

應用程式版本回退需在 SSO repo checkout 已知正常 commit，重新 push 同一個 `prod` tag，再重跑 `Run Ansible`。database migration 若不向下相容，使用切換前 RDS snapshot/dump 恢復，並保持完整停機窗口。

## E. 驗證清單

以 dev 為例（prod 換成 `sso.coseeing.org`；DNS 切換前用 D.6 的 `--resolve`／hosts 檔與 `-k` 檢查，切換後再不加 `-k` 全部做一次）。playbook 已在 Docker network 內檢查 Hydra admin ready、Kratos ready 與 issuer；下列項目需要人做：

- `curl https://sso-dev.coseeing.org/kratos/health/ready` 回 200。
- `curl https://sso-dev.coseeing.org/.well-known/openid-configuration` 的 `issuer` 是 `https://sso-dev.coseeing.org`。
- `https://sso-dev.coseeing.org/kratos/schemas/identity.schema.json` 回 schema。
- `https://sso-dev.coseeing.org/center/welcome` 正常顯示。
- 不帶 token 打 `https://sso-dev.coseeing.org/hydra/admin/clients` 回 401（不是 502、不是 200）；帶 `sso-admin` client 取得的 token（B 節）回 200。
- 註冊測試帳號：收到驗證信、完成驗證、登出再登入、密碼復原、設定 2FA。dump 模式的 dev 在 mailpit 讀信（C.4），並確認沒有任何信從 Gmail 寄出（Gmail 寄件備份中沒有 dev 的信）。
- dev（dump 模式）：用一個 prod 既有帳號登入成功，表示加密 secret 與資料一致；Google 登入連到既有帳號。
- Google 登入。
- a11yvillage 完成一次登入與 callback。
- 新註冊帳號的密碼雜湊以 `$2a$12$` 開頭（部署映像以 `HASHERS_BCRYPT_COST=12` 使用 cost 12）；可用帶 `sso.admin` token 的 `GET /kratos/admin/admin/identities/<id>?include_credential=password` 確認。
- 主機上 `docker compose ps`（`/data/sso-dev`）全部 running，migrate container 為 exited 0；dump 模式的 dev 另有 `mailpit`。

## F. Secret 輪換

輪換只在明確要求時發生：`Run Ansible` 的 `sso_rotate` 選一個動作，並填一個這次專用的 `sso_rotation_id`（英數與 `.`、`_`、`-`，最多 64 字元，例如 `prod-hydra-system-2026-12-05`）。一般部署（`sso_rotate=none`）永遠不輪換。

同一個 rotation id 只會套用一次：id 記在 secret 的 `SSO_ROTATION_IDS`，用同一個 id 重跑（例如重跑失敗的 workflow）不會再產生新值，只會補完尚未完成的步驟。要再輪換一次就用新的 id。

### F.1 動作一覽

| `sso_rotate` | 做什麼 | 對使用者的影響 |
| --- | --- | --- |
| `hydra-system` | 產生新 `HYDRA_SYSTEM_SECRET`，舊值移到 `HYDRA_SYSTEM_SECRET_OLD` 清單最前面，重新部署 | 無。新值負責加密，舊值繼續解密 |
| `kratos-cookie` | 同上，對 `KRATOS_COOKIE_SECRET` | 無。舊 cookie 仍可驗證 |
| `kratos-cipher` | 同上，對 `KRATOS_CIPHER_SECRET`（新值 32 字元） | 無 |
| `drop-old-kratos-cookie` | 刪除 `KRATOS_COOKIE_SECRET_OLD`，重新部署 | 以舊 cookie secret 簽的 session 失效，使用者需重新登入；等 session 都過期後再做就沒影響 |
| `oathkeeper` | 產生新 `OATHKEEPER_SHARED_SECRET`，重新部署 | 無。SSO 的 access rules 目前用 `noop` mutator，沒有服務驗證這個 header |
| `db-passwords` | 兩個 MySQL 帳號換新密碼，不停機（見 F.2） | 無 |
| `sso-admin-client` | 產生新 secret，更新 Hydra `sso-admin` client，驗證新 secret 能拿到 token 後才寫回 `SSO_ADMIN_CLIENT_SECRET` | 已發出的 token 到期前仍有效；使用舊 secret 的工具要改用新值 |

Ory 的 secret 都是清單：第一個值負責加密／簽章，其餘只用於解密／驗證。playbook 把 `<KEY>` 與 `<KEY>_OLD` 依序 render 成 `SECRETS_SYSTEM_0..n`、`SECRETS_COOKIE_0..n`、`SECRETS_CIPHER_0..n`。依據：

- Hydra（[Secrets and key rotation](https://www.ory.com/docs/hydra/self-hosted/secrets-key-rotation)）："only the first key is used for encryption while all keys from the list are used for decryption"；"existing data won't be automatically re-encrypted using the new key … It's therefore imperative that the old key is added to the list"。
- Kratos（[Secret key rotation](https://www.ory.com/docs/kratos/guides/secret-key-rotation)）："add the new secrets to the top of the list and keep the old secrets around"；cipher secret 用於加解密 OIDC 登入方式的 token。

### F.2 哪些舊值能移除，以及 DB 密碼輪換順序

- **`HYDRA_SYSTEM_SECRET_OLD` 永遠保留。** Hydra v26.2.0 沒有重新加密既有資料的指令（`hydra migrate` 沒有這類子命令），JWKS 私鑰等資料一直用舊值加密。本機以 `oryd/hydra:v26.2.0` 實測：用 A 建立 JWK set 後，`SECRETS_SYSTEM_0=B, SECRETS_SYSTEM_1=A` 可讀（200）；只留 B 則回 500（`cipher: message authentication failed`）。因此沒有 `drop-old-hydra-system` 動作。
- **`KRATOS_CIPHER_SECRET_OLD` 保留。** 同樣沒有重新加密機制；移除後，以舊值加密的 OIDC token 無法解密。因此沒有 `drop-old-kratos-cipher` 動作。
- **`KRATOS_COOKIE_SECRET_OLD` 可以移除**，但要等用舊值簽的 session 全部過期：Kratos 預設 `session.lifespan` 為 24 小時（SSO 的 `kratos.yml` 沒有覆寫）。建議輪換後至少等 7 天再跑 `drop-old-kratos-cookie`。
- 輪換加密 secret 無法讓外洩的舊值失效：只要舊值仍在清單裡，持有舊值與資料庫內容的人仍能解開舊資料。輪換的效果是新資料改用新值保護。

`db-passwords` 的順序（MySQL 8.0.14 起的 dual password）：

1. 把兩個新密碼先寫進 secret（`HYDRA_DB_PASSWORD_NEXT`、`KRATOS_DB_PASSWORD_NEXT`），不會遺失。
2. `ALTER USER … IDENTIFIED BY '<new>' RETAIN CURRENT PASSWORD`：新舊密碼同時有效，執行中的 container 不受影響。若新密碼已能登入（上次中斷過）就跳過。
3. 把 DSN 換成新密碼，刪除 `_NEXT`。
4. 部署：`.env` 改變，container 以新 DSN 重建。
5. 健康檢查通過後 `ALTER USER … DISCARD OLD PASSWORD`。

### F.3 切換後第一次輪換（建議）

舊 prod 的 Hydra/Kratos secret、Google OAuth client secret 與 Gmail app password 都曾提交在 SSO repo 的 `.env`，切換穩定後依序：

1. `Run Ansible`：`deploy_site=prod`、`sso_rotate=hydra-system`、`sso_rotation_id=prod-hydra-system-<日期>`。
2. 同樣方式跑 `kratos-cookie`、`kratos-cipher`（各用自己的 id）。
3. 每次之後驗證既有使用者登入、既有 session、Google、2FA、Hydra discovery、JWKS 與 a11yvillage client。
4. 至少 7 天後跑 `drop-old-kratos-cookie`。`HYDRA_SYSTEM_SECRET_OLD`、`KRATOS_CIPHER_SECRET_OLD` 保留。
5. Google OAuth：新環境從一開始就用 A.3 新增的第二個 client secret；舊 prod 下線後在 Google Cloud Console 刪除舊 secret（D.8）。Gmail：新環境用自己的 app password，舊的那組在舊 prod 下線後撤銷。這兩個不在 playbook 的輪換範圍內；之後要再換，同樣是新增 → 更新 `prod/sso`／`dev/sso` → `sso_rotate=none` 重新部署 → 驗證 → 刪除舊的。

prod 的 DB 帳號、`OATHKEEPER_SHARED_SECRET` 與 `SSO_ADMIN_CLIENT_SECRET` 是切換時新產生的，沒有外洩，不需要第一次輪換。

### F.4 prod 輪換後同步 dev（dev 從 prod dump 匯入時）

dev 與 prod 共用三個加密 secret。prod 每次跑 `hydra-system`、`kratos-cookie`、`kratos-cipher` 或 `drop-old-kratos-cookie` 之後：

1. 在 Secrets Manager 把 `prod/sso` 的 `HYDRA_SYSTEM_SECRET`、`KRATOS_COOKIE_SECRET`、`KRATOS_CIPHER_SECRET` 與三個 `_OLD` key 原樣複製到 `dev/sso`（prod 沒有的 `_OLD` key 從 dev 刪掉）。
2. 跑一次 dev 的 `Run Ansible`。dev 既有資料是用舊值加密的，舊值已在 `_OLD` 清單裡，所以不需要重新匯入 dump。

沒同步之前，dev 的部署會在 preflight 停下並列出不一致的 key 名稱（不會部署，也不會改任何東西）。想讓 dev 的資料也更新到最新，就用新的 `sso_dev_reset_id` 清空並重新匯入一份 dump（C.2–C.5）。dev 本身不能跑這四種輪換。

## G. 合併 `coseeing/SSO#18`（breaking）前後

SSO#18 刪除 SSO repo 提交的 `.env`、移除 demo 服務，本機 compose 改用打包映像。合併前必須：

- 新環境（至少 dev；舊 prod 要被取代時，prod 切換也要完成）上線並通過 E 節驗證。
- 舊 prod 不受影響（請舊主機負責人確認）：舊 prod 在另一台主機上，用的是那台主機上已部署的設定；SSO#18 刪除 repo 裡的 `.env` 不會改變它，只要那台主機不會在 prod 切換前從 SSO repo 重新拉取並部署。
- 通知所有開發者預定合併時間。開發者本機要做的事寫在 SSO#18 的說明裡（備份 `.env`、`git pull`、還原、`docker compose down --remove-orphans && docker compose up -d --build`）。

## H. 疑難排解

所有命令都在對應環境目錄執行：prod `/data/sso-prod`，dev `/data/sso-dev`。

- **playbook 一開始就回報沒有 Traefik**：確認 `/data/entry/entry/traefik.yml` 與既有 `entry` network。不要建立空檔繞過檢查；先修復 Traefik stack。
- **Traefik 502**：執行 `docker compose ps`、`docker compose logs center kratos hydra`，確認服務不是 migration failure；再用 `docker network inspect entry` 與 `docker network inspect sso-prod`（dev 用 `sso-dev`）確認 public services 同時加入正確網路。檢查 container 名稱是否為 prod 的 `sso-center-prod`／`sso-kratos-prod`／`sso-hydra-prod`／`sso-oathkeeper-prod`，或 dev 的 `sso-center-dev`／`sso-kratos-dev`／`sso-hydra-dev`／`sso-oathkeeper-dev`。`/hydra/admin`、`/kratos/admin` 回 401 是正常的（沒有帶 `sso.admin` token）；回 502 時看 `docker compose logs oathkeeper hydra-admin kratos-admin`。
- **`/kratos/...` 回 404**：先看是誰回的。Traefik 沒有 router 時是純文字 `404 page not found`、沒有其他 header；Kratos 回的同樣文字會另外帶 `set-cookie: csrf_token_…` 與 `vary: Origin`；`/kratos/schemas/...` 由 nginx 回 HTML 的 `404 Not Found`。後兩種表示 router 正常，但 `/kratos`（或 `/kratos/schemas`）前綴沒有被去掉。檢查 label：`docker inspect sso-kratos-dev --format '{{json .Config.Labels}}' | jq` 中應為 `…stripPrefix.prefixes=/kratos`；寫成 `prefixes[0]=/kratos` 時 Traefik 不報錯，但解析出空的清單，什麼都不去掉（devops#67 前的 playbook 就是這樣）。
- **Traefik log 有 `sso--sso`／`sso-dev` resolver 的 ACME 申請失敗**：預期的，不用處理（A.5）。proxied 時 TLS-ALPN challenge 到不了 Traefik，而 security group 不允許切成 DNS only。網站照常用 Cloudflare 的 edge 憑證服務；不要為了簽憑證把記錄改成 DNS only。
- **瀏覽器在 TLS handshake 就失敗（例如 `ERR_SSL_VERSION_OR_CIPHER_MISMATCH`），還沒看到 Cloudflare 的錯誤頁**：hostname 不在 Universal SSL 涵蓋範圍（兩層子網域，例如 `sso.dev.coseeing.org`）。SSO 只用 `sso.coseeing.org` 與 `sso-dev.coseeing.org`（A.5）。
- **Cloudflare 526（Invalid SSL certificate）**：zone 的 SSL/TLS 模式被改成 Full (strict)，而 origin 只有 Traefik 的自簽憑證。改回 Full，或先完成 I 節的 origin 憑證。
- **`hydra-migrate` 或 `kratos-migrate` 失敗**：`Run Ansible` 會在 `docker compose up` 失敗或逾時（最多 15 分鐘）時停下，並在 log 印出 `docker compose ps -a`、每個失敗服務的錯誤行與最後 100 行 log（secret 已遮蔽）。migrate container 不會自動重試（`restart: "no"`），失敗就結束，不會一直卡住。要在主機上自己看：執行 `docker compose ps -a`，再用 `docker compose logs --no-log-prefix hydra-migrate | grep -E -A3 '^-+ ERROR -+$|^Error '` 找真正的錯誤（Ory 把錯誤印在一段超過 100 行的 Go stack trace 上方，`--tail 100` 會看不到）。核對 DSN database 名稱、URL encoding、RDS 3306 security group、帳號只對應自己的 database，以及 RDS TLS/連線限制。修正後重跑 `Run Ansible`，不要手動略過 migration 啟動主服務。
- **migration 出現 `Error 1832 (HY000): Cannot change column ... used in a foreign key constraint`**：MySQL 在非 strict 的 `sql_mode` 下不允許把 foreign key 欄位從 NULL 改成 NOT NULL。coseeing-main 使用 RDS 預設 parameter group `default.mysql8.4`，它的 `sql_mode` 只有 `NO_ENGINE_SUBSTITUTION`。playbook 寫入 `.env` 時會在 `HYDRA_DSN`／`KRATOS_DSN` 後面加上 `sql_mode=<MySQL 8.4 預設的 strict 模式>`，只套用到 SSO 的連線（Secrets Manager 裡存的 DSN 與密碼不變）。DSN 已經自帶 `sql_mode` 參數時，playbook 不會覆蓋。前一次失敗留下做到一半的 migration 時，重跑會從中斷處繼續。
- **Hydra JWKS、OAuth client secret 或登入資料解不開**：優先比對切換前的 `HYDRA_SYSTEM_SECRET`、`KRATOS_CIPHER_SECRET` 與 `KRATOS_COOKIE_SECRET`。立即恢復正確舊值或 `_OLD` 清單並重新部署；不要以重新產生 secret、刪除 JWKS 或重建 client 當成修復。
- **playbook 第一步就停在 prod 加密 secret**：依 D.1 把三個值放進 `prod/sso` 再重跑；這一步之前沒有任何變更。
- **playbook 停在「is not complete」**：訊息列出缺少的 key 名稱。Google/Gmail 由人填；DSN 缺少但 MySQL 帳號已存在時，要人工填入該帳號的 DSN（playbook 不知道它的密碼，也不會改它）。
- **playbook 停在暫停點（database 沒有 table）**：prod 是 D.4 的匯入步驟；dev（dump 模式）是 C.3。匯入後重跑，dev 重跑時 `sso_dev_reset_id` 留空。
- **dev 停在「dev filled from a prod dump to use exactly prod's encryption secrets」**：訊息列出和 `prod/sso` 不同的 key 名稱。依 C.1 步驟 3（或 prod 輪換後依 F.4）把三個值與 `_OLD` 原樣複製到 `dev/sso` 再重跑；這一步之前沒有任何變更。
- **dev 停在「holds values of prod's Hydra/Kratos encryption secrets」**：`dev/sso` 用的是 prod 的 secret，但 `SSO_DEV_FROM_DUMP` 不是 `true`（variable 被刪掉或打錯）。把它設回 `true`；真的要改回空 database 的 dev，依 C.6。
- **`sso_dev_reset_id` 沒有清空 database**：同一個 id 只執行一次（log 有「was already used」）。要再清空一次就換新的 id。
- **dev 匯入後 session 沒有被清掉**：log 的「Clear the sessions and tokens copied from prod」被略過，表示這次匯入對應的 id 已記在 `dev/sso` 的 `SSO_ROTATION_IDS.dev-dump-cleanup`（通常是手動清空後重新匯入，沒有新的 reset id）。用新的 `sso_dev_reset_id` 清空、重新匯入、再部署。
- **dev 的信沒有出現在 mailpit**：`docker compose logs --no-log-prefix kratos | grep -i courier`、`docker compose ps mailpit`。不要為了測試改成 `SSO_DEV_SEND_MAIL=true`：收件人是 prod 的真實使用者。之後從 dump 模式改成寄真信時，`mailpit` container 會留著（compose 不移除孤兒 container），執行 `docker rm -f sso-mailpit-dev` 移除即可。
- **log 出現「deployed dark」、新 stack 沒有回應**：這台主機上還有其他 container 路由同一個 Host（log 列出名稱）。舊 prod 在另一台主機，正常不會發生；查清楚那些 container 是什麼再停止，然後重跑 `Run Ansible`。
- **輪換中斷**：用**同一個** `sso_rotation_id` 重跑，會補完剩下的步驟，不會再產生新值。
- **dev、prod 與舊 stack 串錯環境**：檢查 internal URLs 是否使用 `sso-kratos-{prod,dev}`、`sso-kratos-admin-{prod,dev}`、`sso-hydra-admin-{prod,dev}`，network 是否為 `sso-prod` 或 `sso-dev`。不要改回 `http://kratos:...`、`http://hydra:...` 或 network `sso`：那是舊式 stack 的名稱：這台主機上若有人啟動舊式 compose，Docker DNS 會解析到它，沒有則解析失敗。
- **映像檔看起來沒有更新**：先確認 `upload-to-ecr` 的 `target_env` 與 `Run Ansible` 的 `deploy_site` 相同，五個 repositories 的 tag 都已更新，再查看 Ansible 的 untag/pull 步驟。不要只重啟 container。

## I. 後續強化（不阻擋部署）

1. 收斂 EC2 role `coseeing-ec2-common` 的權限（A.2）：目前有 ECR push／管理、RDS／S3／VPC full access 與 `SecretsManagerReadWrite`，SSO 只需要五個 repository 的 pull。
2. 讓 Cloudflare 驗證 origin 憑證（zone 改 Full (strict)）：給 Traefik 一張有效的 origin 憑證，例如 Cloudflare Origin CA 憑證（file provider）或改用 DNS-01 challenge 的 ACME resolver（需要 Cloudflare API token）。完成前 zone 必須維持 Full（A.5）。
