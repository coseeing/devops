# SSO 線上部署 SOP

這是 SSO 線上部署（dev、prod）唯一的 SOP，取代原本 devops 的 `docs/sso-deployment-sop.md` 與 SSO repo 的 `docs/sso-deploy-prerequisites-sop.md`。本機開發仍以 `coseeing/SSO` 的 README 為準。

本 SOP 適用於 `coseeing/SSO` 的 Kratos、Hydra、Kratos schemas、Oathkeeper 與 center，部署目標固定為 AWS 帳號 `622913514517`、Region `ap-northeast-1`。prod 使用 `sso.coseeing.org` 與 `/data/sso-prod`；dev 使用 `sso.dev.coseeing.org` 與 `/data/sso-dev`。兩套環境與舊的 SSO stack 都在 `coseeing-stack-v2` 這同一台主機上（目前唯一執行中的 EC2：`coseeing-instance`，`i-02a1656d9b919d1d1`），所以新 stack 的每個名稱都帶 `-prod`／`-dev`，不與舊 stack 共用（A.5）。

部署分成兩段：SSO repo 的 `upload-to-ecr` workflow 建置五個映像檔，devops repo 的 `Run Ansible` workflow（`deploy_type=sso`）再把指定環境更新到主機。映像檔推上 ECR 之後的設定（Secrets Manager、產生 secret、RDS database 與帳號、Hydra admin client、健康檢查）都由同一個 playbook 處理，而且每一步都是「沒有才建立」，重跑不會重新產生或覆蓋任何既有值。

## 0. 人工步驟總覽

只剩下列事情需要人做，其餘都由 `Run Ansible` 自動完成：

| # | 人工步驟 | 何時 | 為何不能自動化 |
| --- | --- | --- | --- |
| 1 | 建立五個 ECR repositories、SSO repo 的 OIDC role 與 variables（A.1、A.4） | 一次 | 在映像檔建置之前，不屬於部署流程 |
| 2 | 給 devops GitHub role 加 IAM 權限（A.2） | 一次 | IAM 變更需由帳號管理者審核 |
| 3 | Google OAuth client、Gmail app password，填進 `dev/sso`／`prod/sso`（A.3） | 每個環境一次 | 只能在 Google 主控台取得 |
| 4 | prod：從舊 prod 主機複製三個 Hydra/Kratos 加密 secret 到 `prod/sso`（D.1） | 切換一次 | 必須是舊站實際用的值，否則搬過來的資料解不開 |
| 5 | dev 的 DNS 記錄（A.5） | 一次 | 在 Cloudflare 操作；prod 的 `sso.coseeing.org` 已指向同一台主機，不需更動 |
| 6 | prod：停止舊 stack、mysqldump 舊資料並匯入 RDS（D.4） | 切換一次 | 由負責人親自操作；playbook 在此暫停 |
| 7 | dev：從 prod 匯入 a11yvillage client（C.5） | 一次 | 跨環境複製 client，Hydra 也不會回傳 client secret |
| 8 | 驗證清單（E） | 每次上線 | 需要人登入、收信、2FA 與判斷 |

整體順序：

1. 完成 A 節（ECR、IAM、Google、Gmail、DNS、Traefik 確認）。
2. dev：C 節首次部署，E 節驗證。
3. prod：D 節切換（需維護窗口），E 節驗證，F.3 第一次輪換。
4. 通知其他開發者後，才合併 `coseeing/SSO#18`（G 節）。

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

尾端六個 `?` 對應 Secrets Manager 自動附加的 suffix，不可省略。CreateSecret 若要限制在這兩個名稱，可用 `secretsmanager:Name` condition。

主機本身以 `aws ecr get-login-password` 登入 ECR（`common/post-common.yml`）。已唯讀確認（2026-12-05）：instance profile `coseeing-stack-v2-EC2InstanceProfile-…` 的 role `coseeing-ec2-common` 掛有客戶管理的 `AmazonElasticContainerRegistryPrivateAccess`，內容是 `ecr:GetAuthorizationToken` 等（resource `*`）加上對本帳號所有 repository 的 `ecr:*`，所以 pull 已涵蓋，不需新增權限。

後續強化（不阻擋部署）：這個 role 權限過寬。ECR policy 同時允許 push 與 repository 管理（`ecr:*`、`ecr:PutImage`），另外還掛了 `AmazonRDSFullAccess`、`AmazonS3FullAccess`、`AmazonVPCFullAccess`、`SecretsManagerReadWrite`、`AmazonAthenaFullAccess`。SSO 只需要五個 repository 的 pull（`ecr:BatchGetImage`、`ecr:GetDownloadUrlForLayer`、`ecr:GetAuthorizationToken`）；Secrets Manager 與 RDS 管理帳號都由 GitHub runner 讀取，主機不需要。收斂前先確認同主機上其他服務的實際需求。

網路：`coseeing-stack-v2` 的 security group 必須能連到 RDS `coseeing-main`（`coseeing-main.c36wy6akucw9.ap-northeast-1.rds.amazonaws.com:3306`）；不要把 RDS 3306 開放給公網。主機需能從 Docker Hub 拉 `curlimages/curl:8.7.1`（health check 與 Hydra admin API 呼叫用）。

### 3. Secrets Manager：只需人工填的 key

playbook 會自動建立 `dev/sso`、`prod/sso`（Plaintext JSON），並補上所有能產生的 key。人只需要填下表標「人工」的 key；可以在第一次執行前先建立 secret，也可以等第一次執行建立後再補（playbook 會停下並列出缺哪些 key）。

| Key | 來源 | 說明 |
| --- | --- | --- |
| `KRATOS_GOOGLE_CLIENT_ID`、`KRATOS_GOOGLE_CLIENT_SECRET` | 人工 | Google OAuth client；redirect URI 為 `https://<domain>/kratos/self-service/methods/oidc/callback/google` |
| `KRATOS_GMAIL_ADDRESS`、`KRATOS_GMAIL_APP_PASSWORD` | 人工 | Kratos courier 寄件帳號與 app password |
| `HYDRA_SYSTEM_SECRET`、`KRATOS_COOKIE_SECRET`、`KRATOS_CIPHER_SECRET` | dev：自動產生；**prod：人工**（D.1） | `KRATOS_CIPHER_SECRET` 長度必須剛好 32 |
| `HYDRA_DSN`、`KRATOS_DSN` | 自動 | 連同 MySQL 帳號一起產生；見 B 節 |
| `OATHKEEPER_SHARED_SECRET` | 自動 | Oathkeeper header mutator 的共享 secret |
| `SSO_ADMIN_CLIENT_SECRET` | 自動 | Hydra `sso-admin` client 的 secret |
| `TRUSTED_CONSENT_CLIENT_IDS` | 自動（預設空字串） | 允許自動 consent 的 client ID 清單，需要時人工改 |
| `HYDRA_SYSTEM_SECRET_OLD`、`KRATOS_COOKIE_SECRET_OLD`、`KRATOS_CIPHER_SECRET_OLD` | 輪換時自動 | 舊值清單（JSON array，或單一字串），見 F 節 |
| `SSO_ROTATION_IDS` | 輪換時自動 | 已套用的 rotation id，防止重複輪換 |

Secret 值只能進 Secrets Manager。不要貼到 GitHub variables、workflow inputs、Actions log、issue、PR 或本 repository。主機上的 `/data/sso-prod/.env`、`/data/sso-dev/.env` 由 playbook 以 mode `0600` 寫入，所有碰到 secret 值的 Ansible task 都用 `no_log`。

Google 登入（Kratos OIDC）：

新環境沿用**既有**的 Google OAuth client，只為它新增第二個 client secret（負責人決定，不另建 client）：

1. Google Cloud Console → **APIs & Services** → **Credentials** → **OAuth 2.0 Client IDs** → 開啟目前 SSO 使用的 client。
2. **Authorized redirect URIs** 加上 dev 的 `https://sso.dev.coseeing.org/kratos/self-service/methods/oidc/callback/google`。prod 的 `https://sso.coseeing.org/kratos/self-service/methods/oidc/callback/google` 舊環境已在用，保留不動。儲存。
3. 在 **Client secrets** 按 **Add secret**（一個 client 最多兩個 secret）。新 secret 只會完整顯示一次，直接複製。
4. 在 Secrets Manager 的 `prod/sso` 與 `dev/sso` 都填入：`KRATOS_GOOGLE_CLIENT_ID` 為這個 client 的 ID（與舊環境相同），`KRATOS_GOOGLE_CLIENT_SECRET` 為步驟 3 的新 secret。
5. OAuth consent screen 若在 testing 狀態，測試帳號要加進 test users。

**警告：舊 prod 下線前，絕對不要「重設」或刪除舊的 client secret。** 舊環境仍用它登入 Google，重設或刪除會讓舊環境的 Google 登入立刻失效。舊 prod 下線（D.8 確認期結束、不再需要回退）後，才在同一頁刪除舊 secret；它曾提交在 SSO repo 的 `.env`，必須刪除。

寄信（Kratos courier，Gmail SMTP）：

- compose 組成 `smtp://${KRATOS_GMAIL_ADDRESS}:${KRATOS_GMAIL_APP_PASSWORD}@smtp.gmail.com:587/?starttls=true`，寄件人名稱 `SSO`。只有 `sso-kratos-prod`／`sso-kratos-dev` 帶 `--watch-courier`，信只寄一次。
- Gmail 帳號要開兩步驟驗證才能建立 app password。每個環境建立自己的一組（同帳號可有多組，新增不影響舊環境）；舊 `.env` 裡外洩的那組等舊環境下線、SSO#18 合併後再撤銷。
- app password 是 16 個英文字母，不需 URL encode；改用其他 SMTP 帳密時，含 `@`、`:`、`/` 的值要先 URL encode。
- 新環境沒有 `mailslurper`，驗證信、復原信都會真的寄出。

Database 備註：

- RDS database 以 `utf8mb4_0900_ai_ci` 建立；舊本機 `db/initdb.sh` 用 `utf8mb4_unicode_ci`。`mysqldump --databases` 產生的是 `CREATE DATABASE IF NOT EXISTS`，database 已由 playbook 建立時不會改變，各 table 保留 dump 裡自己的 collation。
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

- 主機必須已存在 `/data/entry/entry/traefik.yml` 與 Docker network `entry`。SSO playbook 會在任何安裝或寫檔前檢查 Traefik；不存在會停止。certresolver：prod 使用舊 stack 已在用的 `sso--sso`（同一份 ACME 儲存，切換後第一個請求就有現成的 `sso.coseeing.org` 憑證）；dev 使用 `sso-dev`。resolver 不存在時 playbook 會加進 `traefik.yml` 並重啟 Traefik。resolver 只是 Traefik 靜態設定裡的憑證儲存，不是路由，共用它不會讓兩個 stack 同時回應。
- 建立 `sso.dev.coseeing.org` 的 DNS 記錄並指向 `coseeing-stack-v2` EC2。
- `sso.coseeing.org` 已指向這台主機，prod 切換不需要改 DNS 或 Cloudflare origin。
- 若 Cloudflare proxy 影響首次 TLS-ALPN 憑證簽發，依 H 節暫時切成 DNS only，簽發完成後再恢復 proxy。
- **舊 prod 與新 prod 在同一台主機**（已確認：只有一台執行中的 EC2）。兩者共用 Traefik 與 `entry` network，其餘名稱都分開：

  | 項目 | 舊 SSO stack（SSO repo 的 compose） | 新 prod | 新 dev |
  | --- | --- | --- | --- |
  | Compose project／目錄 | `sso`（例如 `/data/sso`） | `sso-prod`、`/data/sso-prod` | `sso-dev`、`/data/sso-dev` |
  | 內部 Docker network | `sso` | `sso-prod` | `sso-dev` |
  | Container | 未指定 `container_name`（`sso-<服務>-1`） | `sso-<服務>-prod` | `sso-<服務>-dev` |
  | Traefik router／service／middleware | `hydra-public--sso`、`center--sso`、`strip-kratos-public-prefix`… | `sso-service-prod--<名稱>` | `sso-service-dev--<名稱>` |
  | 主機 port | `mailslurper` 的 11025、14436、14437 | 無 | 無 |
  | Host rule | `sso.coseeing.org` | `sso.coseeing.org` | `sso.dev.coseeing.org` |

  唯一重疊的是 Host rule，因此 playbook 每次部署前會用 `docker ps` 找出「其他 compose project 中、label 含 ``Host(`<domain>`)`` 且正在執行」的 container。只要找到，新 stack 的所有 container 都以 `traefik.enable=false` 部署（不對外回應，內部 health check 照常），並在 log 列出那些 container；舊 stack 停止後重跑 `Run Ansible` 才會掛上 router。任何時刻只有一個 stack 回應 `sso.coseeing.org`。

## B. 日常部署

每次部署必須先更新映像檔，再執行 Ansible；只跑第二段可能重啟舊映像檔。

1. 到 `coseeing/SSO` → **Actions** → **upload-to-ecr** → **Run workflow**。
2. `target_env` 選 `dev` 或 `prod`；`build_target` 通常選 `all`。
3. 確認五個預期的 `<repository>:<target_env>` 已成功 push。
4. 到 `coseeing/devops` → **Actions** → **Run Ansible** → **Run workflow**。
5. `deploy_type` 選 `sso`，`deploy_site` 必須與 `target_env` 相同，`stack_name` 通常填 `coseeing-stack-v2`。`sso_rotate` 保持 `none`。
6. workflow 完成後檢查對應目錄：prod 為 `/data/sso-prod`、dev 為 `/data/sso-dev`。

每次執行依序做下列事，任何一步已完成就跳過：

| 步驟 | 做什麼 | 冪等方式 |
| --- | --- | --- |
| Preflight（唯讀） | 檢查輪換參數；prod 檢查三個加密 secret 存在且 `KRATOS_CIPHER_SECRET` 為 32 字元 | 不寫入任何東西；不符就在任何變更之前停止 |
| Traefik 檢查 | 確認 `traefik.yml` 存在 | 唯讀 |
| RDS 預檢 | 讀 RDS-managed 管理帳號、主機安裝 `python3-pymysql`、查哪些 SSO MySQL 帳號已存在 | 唯讀查詢；apt `state: present` |
| Secret 補齊 | secret 不存在就建立；只新增缺少的 key | 已有值的 key 一律不動；只為「還不存在的 MySQL 帳號」產生 DSN |
| Database／帳號 | 建立 `hydra{,_dev}`、`kratos{,_dev}`（utf8mb4／utf8mb4_0900_ai_ci）與 `sso_{hydra,kratos}_{prod,dev}@'%'`，各自只有自己 database 的 `ALL` | `mysql_db state=present` 只建不改；帳號已存在就完全不碰（`update_password: on_create`） |
| prod 暫停點 | prod 的 `hydra`／`kratos` 若沒有任何 table 就停止 | 匯入 dump 後自然通過 |
| 完整性檢查 | 所有必要 key 都在才繼續；列出缺少的 key 名稱 | 唯讀 |
| 是否對外 | 有其他執行中的 stack 也路由同一個 Host 時，新 stack 不掛 Traefik router（A.5） | 每次依當下狀態決定 |
| 部署 | 寫 `.env`／compose、拉映像、`docker compose up`（含兩個 migrate container） | 與先前相同 |
| Hydra admin client | `sso-admin`（`client_credentials`、scope `sso.admin`、audience `https://sso.coseeing.org/admin`）不存在才建立 | 先 GET；404 才 POST，已存在就不動 |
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

## C. dev 首次部署與 a11yvillage client

1. 完成 A 節（ECR、IAM、DNS）。
2. 依 B 節先跑 `upload-to-ecr`：`target_env=dev`、`build_target=all`。
3. 跑 `Run Ansible`：`deploy_type=sso`、`deploy_site=dev`。第一次執行會建立 `dev/sso`、產生所有 secret、建立 `hydra_dev`／`kratos_dev` 與兩個帳號，然後因為缺 Google/Gmail 四個 key 停下（訊息列出 key 名稱）。
4. 在 Secrets Manager 的 `dev/sso` 補上那四個 key，重跑 `Run Ansible`。這次會部署，migrate containers 建立空 schema，並建立 `sso-admin` client。
5. a11yvillage client 仍需人工從 prod 匯出、匯入 dev。在主機上 clone 一份 SSO repo（只為了使用 `scripts/`），輸出 JSON 存到 mode `0600` 的暫存目錄，不得提交 git。prod 切換前從舊 stack 匯出（network `sso`，admin 在 `hydra-admin:4445`）；切換後改用新 prod（`HYDRA_DOCKER_NETWORK=sso-prod`、`HYDRA_ADMIN_URL=http://sso-hydra-admin-prod:4445`）：

```bash
cd /path/to/SSO
umask 077
HYDRA_DOCKER_NETWORK=sso \
HYDRA_ADMIN_URL=http://hydra-admin:4445 \
python3 scripts/export-hydra-client.py a11yvillage \
  --output /secure/temp/a11yvillage.json
```

6. 人工檢查 JSON 的 `client_id`、redirect URIs、grant types 與 CORS 設定，再匯入 dev：

```bash
HYDRA_DOCKER_NETWORK=sso-dev \
HYDRA_ADMIN_URL=http://sso-hydra-admin-dev:4445 \
python3 scripts/import-hydra-client.py /secure/temp/a11yvillage.json
```

7. 從 a11yvillage dev 完成一次登入與 callback 驗證後，安全刪除暫存 JSON。
8. 依 E 節完成驗證清單。

之後要改 a11yvillage 的 redirect URI、CORS 等設定，用 SSO repo 的 `scripts/update-hydra-client.sh`（`PUT` 覆蓋整份設定，client 必須已存在；腳本內 JSON 寫死 a11yvillage）：

```bash
CLIENT_ID=a11yvillage \
HYDRA_DOCKER_NETWORK=sso-dev \
HYDRA_ADMIN_URL=http://sso-hydra-admin-dev:4445 \
sh scripts/update-hydra-client.sh
```

新 prod 用 `HYDRA_DOCKER_NETWORK=sso-prod`、`HYDRA_ADMIN_URL=http://sso-hydra-admin-prod:4445`。

## D. prod 切換

1. **加密 secret（人工，必須先做）**：在 Secrets Manager 建立 `prod/sso`（Plaintext JSON），填入舊 prod 主機實際使用的 `HYDRA_SYSTEM_SECRET`、`KRATOS_COOKIE_SECRET`、`KRATOS_CIPHER_SECRET`（以舊主機上的 `.env` 為準），以及 A.3 的四個 Google/Gmail key。prod 永遠不會自動產生這三個加密 secret；缺任何一個或 `KRATOS_CIPHER_SECRET` 不是 32 字元，playbook 會在第一個步驟、任何變更之前停止。不要用 workflow input 傳這些值（input 會出現在 Actions UI 與 log）。
2. 在 SSO repo 執行 `upload-to-ecr`：`target_env=prod`、`build_target=all`。
3. **準備（可在維護窗口前）**：執行 `Run Ansible`：`deploy_type=sso`、`deploy_site=prod`。它會補上 `OATHKEEPER_SHARED_SECRET`、`SSO_ADMIN_CLIENT_SECRET`、DSN，在 RDS 建立 `hydra`、`kratos` 與 `sso_hydra_prod`、`sso_kratos_prod`，然後在**暫停點**停止：`hydra`／`kratos` 還沒有 table，什麼都沒部署。這個 workflow 失敗是預期的。
4. **停止舊 stack 並匯入 dump（人工，維護窗口）**：在舊 stack 的目錄執行 `docker compose stop`，停止它的**全部** container（包含 Traefik router 所在的 center、hydra、kratos、oathkeeper）。只用 `stop`，不要 `down`，保留 container 以便回退。此刻起到步驟 5 完成前，`sso.coseeing.org` 由 Traefik 回 404，這就是維護窗口。接著建立一致性 dump，**只包含 `kratos` 與 `hydra`**，不可包含 `mysql` 系統 database。使用互動式密碼或受控 login path，不要把密碼放在 command line：

   ```bash
   mysqldump --single-transaction --routines --triggers \
     --databases kratos hydra > sso-prod-YYYYMMDD.sql
   ```

   檢查 dump 大小與 checksum，將它加密保存；以 RDS 管理帳號匯入 RDS 的 `kratos`、`hydra`（database 已由步驟 3 建立）。
5. **切換**：再次執行 `Run Ansible`（`deploy_site=prod`）。暫停點通過後會跑 migration、啟動服務、建立 `sso-admin` client（舊資料裡若已有 `sso-admin` client 則不動它；此時 `SSO_ADMIN_CLIENT_SECRET` 與它不符，跑一次 F 節的 `sso-admin-client` 輪換即可對齊），並做健康檢查。因為舊 stack 已停止，沒有其他 container 路由 `sso.coseeing.org`，新 stack 直接掛上 router 開始回應。若 log 出現「deployed dark」，表示還有舊 container 在跑：停掉它們再重跑，不要手動改 label。
6. 依 E 節直接在 `https://sso.coseeing.org` 驗證（同一台主機，不需要 `--resolve` 或改 DNS）。持續觀察 Kratos、Hydra、center 與 Traefik log。
7. 不需要改 DNS 或 Cloudflare origin。
8. 舊 stack 的 container（已停止）、加密 dump 與切換前備份保留數天。確認期結束、不再回退後，才 `docker compose down` 舊 stack，並刪除 Google 舊 client secret（A.3）。
9. 穩定後立即依 F.3 做第一次輪換：舊值已在 git 歷史外洩。

回退：**一定先停新的，再啟動舊的**，否則兩個 stack 會同時回應 `sso.coseeing.org`（「是否對外」只在部署時判斷，`docker compose start` 舊 stack 不會讓新 stack 自動下線）。

1. `cd /data/sso-prod && docker compose stop`。
2. 評估切換後是否已有新使用者、2FA 或 OAuth 變更。可接受回到切換前資料，就在舊 stack 目錄 `docker compose start`；若必須保留新資料，先停機並規劃資料回搬，不能讓新舊 database 同時寫入。
3. 舊 stack 在跑時，再執行 `Run Ansible`（prod）只會把新 stack 部署成不對外，不會搶走流量。

應用程式版本回退需在 SSO repo checkout 已知正常 commit，重新 push 同一個 `prod` tag，再重跑 `Run Ansible`。database migration 若不向下相容，使用切換前 RDS snapshot/dump 恢復，並保持完整停機窗口。

## E. 驗證清單

以 dev 為例（prod 換成 `sso.coseeing.org`；prod 與舊 stack 同主機，切換前新 prod 不對外，只有 playbook 的內部檢查，切換後才做下列檢查）。playbook 已在 Docker network 內檢查 Hydra admin ready、Kratos ready 與 issuer；下列項目需要人做：

- `curl https://sso.dev.coseeing.org/kratos/health/ready` 回 200。
- `curl https://sso.dev.coseeing.org/.well-known/openid-configuration` 的 `issuer` 是 `https://sso.dev.coseeing.org`。
- `https://sso.dev.coseeing.org/kratos/schemas/identity.schema.json` 回 schema。
- `https://sso.dev.coseeing.org/center/welcome` 正常顯示。
- 不帶 token 打 `https://sso.dev.coseeing.org/hydra/admin/clients` 回 401（不是 502、不是 200）；帶 `sso-admin` client 取得的 token（B 節）回 200。
- 註冊測試帳號：收到驗證信、完成驗證、登出再登入、密碼復原、設定 2FA。
- Google 登入。
- a11yvillage 完成一次登入與 callback。
- 新註冊帳號的密碼雜湊以 `$2a$12$` 開頭（部署映像以 `HASHERS_BCRYPT_COST=12` 使用 cost 12）；可用帶 `sso.admin` token 的 `GET /kratos/admin/admin/identities/<id>?include_credential=password` 確認。
- 主機上 `docker compose ps`（`/data/sso-dev`）全部 running，migrate container 為 exited 0。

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

## G. 合併 `coseeing/SSO#18`（breaking）前後

SSO#18 刪除 SSO repo 提交的 `.env`、移除 demo 服務，本機 compose 改用打包映像。合併前必須：

- 新環境（至少 dev；舊 prod 要被取代時，prod 切換也要完成）上線並通過 E 節驗證。
- 舊 prod 不受影響（負責人確認）：舊 prod 透過 devops 部署，不讀 SSO repo 提交的 `.env`，所以 SSO#18 刪除 `.env` 不會動到舊 prod 的設定。
- 通知所有開發者預定合併時間。開發者本機要做的事寫在 SSO#18 的說明裡（備份 `.env`、`git pull`、還原、`docker compose down --remove-orphans && docker compose up -d --build`）。

## H. 疑難排解

所有命令都在對應環境目錄執行：prod `/data/sso-prod`，dev `/data/sso-dev`。

- **playbook 一開始就回報沒有 Traefik**：確認 `/data/entry/entry/traefik.yml` 與既有 `entry` network。不要建立空檔繞過檢查；先修復 Traefik stack。
- **Traefik 502**：執行 `docker compose ps`、`docker compose logs center kratos hydra`，確認服務不是 migration failure；再用 `docker network inspect entry` 與 `docker network inspect sso-prod`（dev 用 `sso-dev`）確認 public services 同時加入正確網路。檢查 container 名稱是否為 prod 的 `sso-center-prod`／`sso-kratos-prod`／`sso-hydra-prod`／`sso-oathkeeper-prod`，或 dev 的 `sso-center-dev`／`sso-kratos-dev`／`sso-hydra-dev`／`sso-oathkeeper-dev`。`/hydra/admin`、`/kratos/admin` 回 401 是正常的（沒有帶 `sso.admin` token）；回 502 時看 `docker compose logs oathkeeper hydra-admin kratos-admin`。
- **certresolver 在 Cloudflare proxy 後申請失敗**：Traefik 使用 TLS-ALPN challenge。暫時把該 hostname 切成 Cloudflare DNS only，等待憑證成功簽發後再恢復 proxy；同時檢查 443 可達與 `/data/entry/entry/traefik.yml` 中的 `sso--sso`（prod）／`sso-dev` resolver。
- **`hydra-migrate` 或 `kratos-migrate` 失敗**：`Run Ansible` 會在 `docker compose up` 失敗或逾時（最多 15 分鐘）時停下，並在 log 印出 `docker compose ps -a`、每個失敗服務的錯誤行與最後 100 行 log（secret 已遮蔽）。migrate container 不會自動重試（`restart: "no"`），失敗就結束，不會一直卡住。要在主機上自己看：執行 `docker compose ps -a`，再用 `docker compose logs --no-log-prefix hydra-migrate | grep -E -A3 '^-+ ERROR -+$|^Error '` 找真正的錯誤（Ory 把錯誤印在一段超過 100 行的 Go stack trace 上方，`--tail 100` 會看不到）。核對 DSN database 名稱、URL encoding、RDS 3306 security group、帳號只對應自己的 database，以及 RDS TLS/連線限制。修正後重跑 `Run Ansible`，不要手動略過 migration 啟動主服務。
- **migration 出現 `Error 1832 (HY000): Cannot change column ... used in a foreign key constraint`**：MySQL 在非 strict 的 `sql_mode` 下不允許把 foreign key 欄位從 NULL 改成 NOT NULL。coseeing-main 使用 RDS 預設 parameter group `default.mysql8.4`，它的 `sql_mode` 只有 `NO_ENGINE_SUBSTITUTION`。playbook 寫入 `.env` 時會在 `HYDRA_DSN`／`KRATOS_DSN` 後面加上 `sql_mode=<MySQL 8.4 預設的 strict 模式>`，只套用到 SSO 的連線（Secrets Manager 裡存的 DSN 與密碼不變）。DSN 已經自帶 `sql_mode` 參數時，playbook 不會覆蓋。前一次失敗留下做到一半的 migration 時，重跑會從中斷處繼續。
- **Hydra JWKS、OAuth client secret 或登入資料解不開**：優先比對切換前的 `HYDRA_SYSTEM_SECRET`、`KRATOS_CIPHER_SECRET` 與 `KRATOS_COOKIE_SECRET`。立即恢復正確舊值或 `_OLD` 清單並重新部署；不要以重新產生 secret、刪除 JWKS 或重建 client 當成修復。
- **playbook 第一步就停在 prod 加密 secret**：依 D.1 把三個值放進 `prod/sso` 再重跑；這一步之前沒有任何變更。
- **playbook 停在「is not complete」**：訊息列出缺少的 key 名稱。Google/Gmail 由人填；DSN 缺少但 MySQL 帳號已存在時，要人工填入該帳號的 DSN（playbook 不知道它的密碼，也不會改它）。
- **playbook 停在暫停點（prod 沒有 table）**：這是 D.4 的匯入步驟，匯入後重跑。
- **log 出現「deployed dark」、新 prod 沒有回應**：還有其他 container 路由同一個 Host（log 列出名稱，通常是舊 stack）。確認要切換後停止它們，再重跑 `Run Ansible`。
- **輪換中斷**：用**同一個** `sso_rotation_id` 重跑，會補完剩下的步驟，不會再產生新值。
- **dev、prod 與舊 stack 串錯環境**：檢查 internal URLs 是否使用 `sso-kratos-{prod,dev}`、`sso-kratos-admin-{prod,dev}`、`sso-hydra-admin-{prod,dev}`，network 是否為 `sso-prod` 或 `sso-dev`。不要改回 `http://kratos:...`、`http://hydra:...` 或 network `sso`：那是舊 stack 的名稱，同主機的 Docker DNS 會解析到舊 stack。
- **映像檔看起來沒有更新**：先確認 `upload-to-ecr` 的 `target_env` 與 `Run Ansible` 的 `deploy_site` 相同，五個 repositories 的 tag 都已更新，再查看 Ansible 的 untag/pull 步驟。不要只重啟 container。

## I. 後續強化（不阻擋部署）

1. 收斂 EC2 role `coseeing-ec2-common` 的權限（A.2）：目前有 ECR push／管理、RDS／S3／VPC full access 與 `SecretsManagerReadWrite`，SSO 只需要五個 repository 的 pull。
