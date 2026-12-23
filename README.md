# bcs-devops

零侵入的个人 CI/CD 流水线仓库，用于监听 `yuyudeqiu/bk-bcs` 的 `feat/*` 与 `fix/*` 分支推送，自动识别受影响模块并构建镜像推送到国内镜像仓库（如阿里云 ACR 个人版）。

**核心原则**：`yuyudeqiu/bk-bcs` 业务仓库保持 **0 个额外文件、0 个 CI commit**，向社区提 PR 完全干净。

## 目录结构

```text
.github/workflows/build.yml   # 主流水线（Webhook 触发 + 手动触发 + Actions Cache）
config/modules.json           # 目录路径 → 构建目标 / 镜像名映射
scripts/detect-changes.py     # diff 命中计算与 Matrix 生成
worker/src/index.js           # Cloudflare Worker Webhook 中转（验签 + 分支过滤）
worker/wrangler.toml          # Cloudflare Worker 配置
```

## 一次配置步骤

### 1. 配置阿里云 ACR 个人版与 GitHub Secrets

在 `yuyudeqiu/bcs-devops` → **Settings → Secrets and variables → Actions** 添加 4 个 Secrets：

| Secret 名称 | 示例 / 说明 |
|---|---|
| `ACR_REGISTRY` | `registry.cn-shenzhen.aliyuncs.com`（按你的地域） |
| `ACR_NAMESPACE` | 你的 ACR 命名空间 |
| `ACR_USERNAME` | ACR 登录用户名 |
| `ACR_PASSWORD` | ACR 固定密码 |

> 即使还未配置 ACR，也可以在 Actions 页面手动触发 `workflow_dispatch`，将 `push_image` 设为 `false` 做编译验证。

### 2. 创建触发用的 Fine-grained PAT

GitHub → **Settings → Developer settings → Fine-grained tokens → Generate new token**：

- **Repository access**：仅选 `yuyudeqiu/bcs-devops`
- **Repository permissions**：`Contents` → **Read and write**（`repository_dispatch` API 所需）

### 3. 部署 Cloudflare Worker（免费版）

方式一（网页最省事）：
1. 登录 Cloudflare Dashboard → **Workers & Pages → Create Worker**
2. 把 [`worker/src/index.js`](worker/src/index.js) 内容粘贴进去并 Deploy
3. 在 Worker 的 **Settings → Variables and Secrets** 添加：
   - `WEBHOOK_SECRET`（Secret）：任意随机字符串，例如 `openssl rand -hex 24` 生成
   - `GH_TOKEN`（Secret）：第 2 步创建的 PAT
   - `DEVOPS_REPO`（Text）：`yuyudeqiu/bcs-devops`
   - `BRANCH_REGEX`（Text）：`^(feat|fix)/`

方式二（CLI）：
```bash
cd worker
npx wrangler secret put WEBHOOK_SECRET
npx wrangler secret put GH_TOKEN
npx wrangler deploy
```

### 4. 在 `yuyudeqiu/bk-bcs` 配置 Webhook（仅仓库设置，不改代码）

打开 `yuyudeqiu/bk-bcs` → **Settings → Webhooks → Add webhook**：

- **Payload URL**：Worker 部署后的 `https://<your-worker>.workers.dev`
- **Content type**：`application/json`
- **Secret**：与 `WEBHOOK_SECRET` 一致
- **Which events**：仅勾选 **Just the push event**
- 保持 **Active** 勾选 → 保存

## 已纳管模块（共 12 个）

| 模块 | 是否依赖 Tongsuo | 自动触发路径 |
|---|---|---|
| `bcs-bkcmdb-synchronizer` | 否（`CGO_ENABLED=1`） | `bcs-services/bcs-bkcmdb-synchronizer/**` |
| `bcs-cluster-manager` | **是** | `bcs-services/bcs-cluster-manager/**`、`bcs-services/pkg/**` |
| `bcs-cluster-resources` | 否（`CGO_ENABLED=0`） | `bcs-services/cluster-resources/**` |
| `bcs-helm-manager` | **是** | `bcs-services/bcs-helm-manager/**` |
| `bcs-k8s-watch` | 否 | `bcs-services/bcs-k8s-watch/**` |
| `bcs-kube-agent` | 否 | `bcs-services/bcs-kube-agent/**` |
| `bcs-monitor` | 否（`CGO_ENABLED=0`） | `bcs-services/bcs-monitor/**` |
| `bcs-project-manager` | 否 | `bcs-services/bcs-project-manager/**` |
| `bcs-storage` | 否 | `bcs-services/bcs-storage/**` |
| `bcs-user-manager` | **是** | `bcs-services/bcs-user-manager/**` |
| `bcs-webconsole` | 否（`CGO_ENABLED=0`） | `bcs-services/bcs-webconsole/**` |
| `bcs-ui` | 否（Node + `CGO_ENABLED=0`） | `bcs-ui/**` |

> 各模块同时监听自身在 `install/conf/` 下的配置目录。为避免改动 `bcs-common/**` 一次性触发全部 12 个服务重编，**未**将 `bcs-common/**` 加入自动触发；改动 `bcs-common/` 时请通过 Actions 手动触发并填写 `modules`（如 `bcs-cluster-manager,bcs-user-manager`）。

## Diff 与镜像 Tag 规则

- **Webhook 推送触发**：
  - 优先对比 `before..after`（只构建这次推送改动的模块）
  - 如果是新建分支或 force-push（`before` 为全 0 或找不到提交），自动回退到 `merge-base(master)..HEAD`
- **手动触发**：支持选择 `full_branch`（相对 `master`）或 `head_commit`，也支持指定 `modules` 强制构建
- **镜像 Tag**：每次同时推送分支 Tag（如 `:feat-zenlayer-cloud-account`）与提交 Tag（如 `:sha-ce0ea0ba6`）
- **缓存**：
  - `Tongsuo 8.3.2` 静态库缓存（避免每次从源码编译）
  - Go module 缓存
  - npm 缓存（`bcs-ui/frontend/package-lock.json`）
  - Docker BuildKit GHA 层缓存
