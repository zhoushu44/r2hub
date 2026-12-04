# R2 Hub

> 多账号 Cloudflare R2 聚合图床 · 一个接口上传，一套永久直链

把任意多个 Cloudflare 账号的免费 R2 桶接入同一个面板：统一 API 上传、自动轮询分摊额度、操作次数/存储双重配额防护、坏号自动切换、图片永久直链对外访问。单用户设计，中文界面，Docker 一条命令部署。

**生产实例**：https://r2hub.86969678.xyz （管理面板 + API + 短链入口，文档见 [/docs](https://r2hub.86969678.xyz/docs)）

## 功能特性

- **自动开通（Global API Key）** — 只给 CF 邮箱 + Global API Key，服务端自动建桶 / 建 Token / 派生 S3 密钥；加 DNSHE Key 连域名一起自动注册并委托给 CF，100 个账号 100 行粘贴即接入
- **统一上传入口 /smart_upload** — 程序只管发字节：<1MB 服务器中转一次搞定，≥1MB 自动改预签名直传（字节直飞 R2，实测快 3 倍），返回结构一致
- **双重免费额度防护** — 存储（9.5G/桶）+ **操作次数**（Class A 写 95万/月、Class B 读 950万/月，对齐 R2 免费层）双计数，超限桶自动从轮询中剔除，杜绝超额扣费
- **图片自动过期** — 每桶可设 1/3/7/30 天或永久，每小时自动清理（R2 对象 + 记录一起删）；删除免费，清理不消耗配额
- **多账号桶管理** — 每个桶独立凭证，支持批量导入（JSON 数组或每行一条）；每桶可单独设巡检间隔
- **轮询分发 + 故障切换** — 上传自动在健康桶间均摊（并发下精确均匀）；某号临时故障自动换下一个重试
- **统一短链 /b/{key}** — 302 跳转到当前所在桶的公开域名；**桶迁移/换号后链接不死**，业务库存 short_url 即可
- **自动巡检** — 后台按桶各自间隔检查连通性（默认每天，HeadBucket 也耗 Class B 配额），鉴权失败死号自动停用
- **反代友好** — 设 `PUBLIC_BASE` 即返回公网可用的链接，nginx + HTTPS 部署开箱即用
- **API 密钥** — 程序用独立密钥，与管理员密码隔离，可启停/删除/记录使用时间
- **双数据库后端** — 默认 SQLite 零依赖；设 `DATABASE_URL` 切 PostgreSQL 支持多 worker 高并发
- **中文管理页 + 公开 API 文档** — 文档页无需登录可直接分享

## 快速开始

### Docker Compose（推荐）

```bash
git clone https://github.com/zhoushu44/r2hub.git
cd r2hub
cp .env.example .env        # 默认管理员密码 zs1236547
docker compose up -d --build
```

打开 `http://服务器IP:8100`，输入 `zs1236547` 登录。

> ⚠️ `ADMIN_TOKEN=zs1236547` 是初始默认密码。部署到公网 VPS 前请修改 `.env` 中的 `ADMIN_TOKEN` 为长随机字符串后重启容器。

### 使用 CI 发布的镜像

push 到 main 分支后 GitHub Actions 自动构建推送，直接拉取：

```bash
docker pull zhoushu1/r2hub:latest

docker run -d --name r2hub -p 8100:8100 \
  -e ADMIN_TOKEN=zs1236547 \
  -v r2hub-data:/data \
  zhoushu1/r2hub:latest
```

### 本地裸跑（无 Docker）

```bash
py -m venv .venv
.venv\Scripts\pip install -r requirements.txt
set ADMIN_TOKEN=zs1236547
python main.py          # Windows 可直接双击 start.bat
```

## 接入 Cloudflare R2 账号（6 步）

| # | 操作 | 入口 |
|---|------|------|
| 1 | 开通 R2 计划（免费，需绑定支付方式） | CF 控制台左侧 R2 |
| 2 | 创建存储桶 | R2 → 概述 → 创建存储桶 |
| 3 | **开启公共访问** | 桶 → 设置 → 公共访问 → 允许访问（r2.dev） |
| 4 | 创建 API 令牌（对象读和写） | R2 → 管理 R2 API 令牌 |
| 5 | 复制 Account ID + AK + Secret | Secret 只显示一次 |
| 6 | 粘贴到本平台「添加桶」或「批量导入」 | 管理页 |

详细图文教程见部署后的公开文档：**`http://你的地址:8100/docs#cf-setup`**

### 自动接入（推荐，不用手动做 3～6 步）

控制台「自动开通」卡，每行一个账号，竖线分隔：

```
# label|CF邮箱|GlobalAPIKey|桶名(空=auto)|DNSHE_Key(空)|DNSHE_Secret(空)|域名(空=label.de5.net)
acc03|me@mail.com|cfk_xxxx|img-acc03|||              ← 只建桶，域名自己弄
acc04|me@mail.com|cfk_xxxx||cfsd_xxxx|secretxxxx|    ← 全自动：注册 acc04.de5.net → NS 委托 → 绑 img.acc04.de5.net
```

服务端对每行：查 Account ID → 建桶 → 建 Account Token → 派生 S3 AK/SK（`AK=token.id`，`SK=SHA256(token.value)`）→ 入库；带 DNSHE 时额外注册域名、把 NS 指到 CF、等 zone 激活、绑 `img.{域名}`。Global API Key 只在请求时使用，**不落盘**。

> DNSHE（dnshe.com）免费域名：后缀 `de5.net` / `us.ci` / `cc.cd`，每账号 3 个，1 年有效、到期前 180 天免费续期，已收录 PSL 所以 CF 可直接加为 zone。API 在 `my.dnshe.com` → 域名管理 → API 管理 创建。
> 同样逻辑的命令行版：`scripts/onboard.sh`。

等价 API：`POST /api/buckets/provision`，字段见 `/docs#provision`。

## API

完整文档（公开、免登录）：**`/docs`**

所有写操作需请求头 `Authorization: Bearer <密钥>`，密钥分两种：

- **API 密钥**（`r2h_...`）：控制台「API 密钥」页创建，仅限上传相关接口，推荐程序使用
- **管理员 Token**：即 `ADMIN_TOKEN`，拥有全部权限

### 方式一：multipart 直传

```bash
curl -X POST http://localhost:8100/upload \
  -H "Authorization: Bearer r2h_你的密钥" \
  -F "file=@cat.jpg"
```

不指定桶时自动在启用且未满的桶之间轮询；也可 `?bucket=acc01` 强制指定。

### 方式二：预签名直传（推荐）

```python
import requests

BASE = "http://你的地址:8100"
H = {"Authorization": "Bearer r2h_你的密钥"}

p = requests.post(f"{BASE}/api/presign", headers=H,
                  json={"filename": "gen.png", "size": len(img)}).json()
requests.put(p["upload_url"], data=img, headers={"Content-Type": "image/png"})
print(p["short_url"])   # 永久短链
```

### 方式三：统一入口 /smart_upload（最省心）

```python
# 程序只管发原始字节：小文件（<1MB）服务器中转一次搞定；
# 大文件自动返回 upload_url，第二步字节直飞 R2（比中转快 3 倍）。
p = requests.post(f"{BASE}/smart_upload?filename=big.png&content_type=image/png",
                  headers=H, data=img).json()
if "upload_url" in p:                      # 大文件：跟随第二步
    requests.put(p["upload_url"], data=img, headers={"Content-Type": "image/png"})
print(p["short_url"])                      # 两种模式返回结构一致
```

### 响应字段说明

| 字段 | 说明 |
|------|------|
| `short_url` | 统一短链 `{PUBLIC_BASE}/b/{key}`，302 到当前所在桶，**对外分享首选**（桶迁移/换号后链接不死） |
| `url` | 桶公开域名的永久直链（CF 边缘直接出图） |
| `proxied_url` | 未绑域名时走平台代理的通道 |
| `bucket` / `key` | 实际落桶与对象路径（删除、排查用） |

## 环境变量

| 变量 | 默认 | 说明 |
|------|------|------|
| `ADMIN_TOKEN` | `zs1236547` | 管理员密码（网页登录 + 全部 API）。**公网部署务必修改** |
| `PORT` | `8100` | 服务端口 |
| `PUBLIC_BASE` | 空 | **反代部署必配**：对外基础地址（如 `https://r2hub.86969678.xyz`），设置后返回的链接公网直接可用 |
| `MAX_UPLOAD_MB` | `50` | 单文件上传上限（MB） |
| `MAX_BUCKET_GB` | `9.5` | 单桶累计容量阈值，超过自动跳过 |
| `MAX_CLASS_A_MONTH` | `950000` | 单桶月度写操作上限（R2 免费层 100 万/月），超限桶自动从轮询剔除 |
| `MAX_CLASS_B_MONTH` | `9500000` | 单桶月度读操作上限（免费层 1000 万/月） |
| `CHECK_INTERVAL_MIN` | `1440` | 全局巡检间隔（分钟），每桶可用 `check_interval_min` 覆盖；HeadBucket 耗 Class B，默认每天 |
| `SMART_THRESHOLD_MB` | `1` | `/smart_upload` 直传阈值：≥ 此大小走两步直传，< 走中转 |
| `SMART_UPLOAD` | `1` | 设 `0` 关闭 smart_upload 自动分流 |
| `UNHEALTHY_FAILS` | `5` | 连续失败次数达到后标记异常优先跳过 |
| `THREADPOOL_TOKENS` | `100` | 同步线程池大小（同时处理的 S3 操作数） |
| `SPEED_PROBE_BYTES` | `262144` | 健康检查测速探针读取的字节数（默认 256KB，只耗 1 次 Class B） |
| `SPEED_MIN_KBPS` | `100` | 测速低于此值在后台标「偏慢」黄色告警（**不参与选路**，见下） |
| `WORKERS` | `1` | uvicorn 进程数；compose 默认 2，多 worker 建议配 PostgreSQL |
| `DATABASE_URL` | 空 = SQLite | PostgreSQL 连接串，compose 默认指向内置 PG |
| `DB_PATH` | `/data/r2hub.db` | SQLite 路径 |
| `PG_PASSWORD` | `r2hub_change_me` | compose 内置 PostgreSQL 密码 |

## 数据库

- **SQLite**（默认）：零依赖，数据在 `/data` 卷，备份即拷贝 `r2hub.db`
- **PostgreSQL**（compose 默认）：解除多进程写串行，适配高并发与多 worker
- 两种库互不迁移；切换前在管理页查看桶配置，用「批量导入」搬到新库即可

## Docker 镜像发布（CI 自动化）

push 到 `main` 分支 → GitHub Actions 自动：amd64 冒烟测试 → 多架构（amd64+arm64）构建 → 推送 `zhoushu1/r2hub:1.2` 和 `:latest` 双标签。

所需仓库 Secrets：`DOCKER_HUB_USERNAME`、`DOCKER_HUB_TOKEN`（Docker Hub Access Token）。发新版本只需修改 workflow 中 `VERSION:` 一行再 push。master 分支 push 仅构建验证不推送。

## PicGo / Typora 对接

| 项 | 值 |
|----|----|
| API 地址 | `https://你的地址/upload`（本站示例：`https://r2hub.86969678.xyz/upload`） |
| POST 参数名 | `file` |
| JSON 路径 | `url` 或 `short_url` |
| 自定义请求头 | `{"Authorization": "Bearer r2h_你的密钥"}` |

## 常见问题

**图片链接 404？** 三种可能按概率排查：① 桶没开公共访问/没绑域名（CF 控制台 → 桶 → 设置）；② 桶设了图片时效，图被自动过期清理删了（管理页桶列表「图片时效」列）；③ 账号被 CF 封禁，对象随号失效。

**某账号被封了怎么办？** 巡检会自动停用它，新图自动进其他号；该号里已存图片随号失效——重要图建议分散存储并保留本地副本。这正是短链 `/b/{key}` 存在的意义：业务库存 `short_url`，迁移图片后链接自动恢复。

**R2 免费额度用超了会扣费吗？** 不会——r2hub 按桶计数：存储到 9.5G、月写 95 万次、月读 950 万次，任一超限该桶自动从轮询中剔除（管理页可见各桶「本月操作」计数），上传自动落到还有额度的桶。DeleteObject 在 R2 是免费的，图片过期清理不消耗配额。

**上传返回的链接是 127.0.0.1？** 反代部署时设置环境变量 `PUBLIC_BASE=https://你的域名`，返回的 short_url/proxied_url 会用它拼接（见上方环境变量表）。

**上传大文件慢？** 用 `/smart_upload`（≥1MB 自动改预签名直传，字节不经服务器，实测 8MB 快 3 倍）。

**r2.dev 链接会不会限速？** CF 对 r2.dev 有非公开限流，日常看图够用；爆量场景给桶绑自定义域名（需域名托管在同一 CF 账号，控制台「自动开通」带 DNSHE 时会自动完成）。

**为什么选桶不按速度排序？** 实测过：两个不同账号的桶交叉取样各 10 轮，下载速度中位数只差 **0.8%**，而同一桶自身的抖动有 **16~24%**（信噪比 0.08）。原因是所有桶最终都由客户端最近的 Cloudflare 机房出图，R2 本身全球分布，所以**桶之间没有快慢之分**——按速度排序只会把噪声当信号，破坏轮询均摊。速度指标因此只用于后台诊断展示。

**怎么知道有桶坏了？** 后台「存储桶」列表新增「健康」列，并在表格上方对故障桶置顶告警，分级为：鉴权失败 / 连不上 / 能连不能下 / 偏慢 / 有失败记录 / 未检查 / 已停用。「能连不能下」是 `HeadBucket` 通过但实际出图或测速失败的情况（鉴权漂移、endpoint 失效、账号被限），以前这种桶会被判为健康。

**忘记管理员密码？** 修改 `.env` 的 `ADMIN_TOKEN` 重启容器即可，密钥管理的 API 密钥不受影响。

## 文件结构

```
r2hub/
├── main.py            # FastAPI 全部路由（含 /smart_upload 与 /api/buckets/provision 自动开通）
├── s3util.py          # boto3 客户端缓存、选桶策略（配额感知轮询）、操作计数
├── cfprovision.py     # Cloudflare 控制面客户端 + 自动开通流程（建桶/绑域名/派生凭证）
├── dnshe.py           # DNSHE 免费域名 API 客户端（注册/NS 委托）
├── db.py              # SQLite / PostgreSQL 双后端
├── static/index.html  # 中文管理控制台（自动开通卡、确认弹窗、配额/时效展示）
├── static/docs.html   # 公开 API 文档（含部署配置、三方式上传对比）
├── scripts/onboard.sh # 服务器端一键开通脚本（与接口等价）
├── full_test.py       # 46 项回归测试
├── stress_test.py     # 高并发压测脚本
├── start.bat          # Windows 一键启动
├── Dockerfile
├── docker-compose.yml # 含内置 PostgreSQL
└── .github/workflows/docker-publish.yml
```

## License

MIT
