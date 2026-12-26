# 无足鸟古诗词学习助手（bai）

> 古诗词学习与长文深度阅读的跨端应用。**免费 · 易用 · 安全 · 开源**。
>
> 用户认证由独立 auth 服务统一承载，书籍云同步密钥仅存服务端，亦可自行部署。开源地址：<https://github.com/wuzuniao/bai>

[![License](https://img.shields.io/badge/license-GPLv3-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-latest-009688.svg)](https://fastapi.tiangolo.com/)
[![uni-app x](https://img.shields.io/badge/uni--app%20x-latest-2B9938.svg)](https://doc.dcloud.net.cn/uni-app-x/)
[![MariaDB](https://img.shields.io/badge/MariaDB-12.3_(LTS)-003545.svg)](https://mariadb.org/)

---

## 功能特性

- **首页诗词**：内置原创长诗《无题》逐字拼音注音呈现，支持划词选区（复制/想法/划线/词典查询/分享）、朗读与简繁切换；随机诗词从后端 13 张正文表（唐诗/宋诗/宋词/五代词/元曲/诗经/楚辞/别集/古文观止/经部/蒙学/赋/乐府）抽取（表间均等 + 表内等概率），点击首页导航或 H5 同标签刷新触发，冷启动始终显示《无题》；每首诗词作为虚拟书支持划词笔记，笔记页可回跳首页展示对应诗词。
- **书架与导入**：支持 TXT（自动编码识别、按章节解析）、PDF、EPUB、Markdown、DOCX、MOBI/AZW3 导入（`.azw`/`.prc` 归一为 MOBI，`.kfx` 拒绝；`.doc` 纯客户端转换为 DOCX）；未登录可离线导入，登录后自动注册云端并迁移；书架支持搜索、批量删除、拖拽排序与卡片样式（纯白/深灰）。
- **深度阅读器**：字号/字体/背景/翻页模式（滚动/覆盖/平移，App 端另有仿真）/日夜设置、目录抽屉、书签、划线、想法批注、划词查词典、听书（App 三端与 H5 支持，含音色选择、App 端后台播放与本地音频缓存）、分享长图导出相册；阅读进度与笔记云端跟随；笔记子页按书汇总想法/划线条数并支持自定义排序。
- **词典查询**：划词查询教育部《重編國語辭典修訂本》《國語辭典簡編本》《成語典》与开源中文词典，多字典卡片简繁对照、多读音切换、同音字语音播报、原版字形图渲染，支持保存图片/分享；首页诗词简繁切换复用同一转换口径。
- **阅读统计与排行**：阅读时长按周/月/年统计（总时长/阅读天数/日均/笔记数、时长分布、书籍榜、年粒度阅读时段分布），全体用户时长排行榜；时长上报带防刷（按日封顶 + 节奏校验）。
- **活动激励**：每日签到（自然周档位）、阅读时长五档奖励、补签（黑铁及以上会员每月 3 次）、铜满进银/银满进金自动进位、活动页总资产展示灵石（0 隐藏，货币钱包由 auth 统一托管，多项目共用）。
- **会员与云同步**：灵石购买黑铁会员（服务端计价 1 灵石/月，auth 单事务扣灵石并授权；金币与灵石可在 auth 个人信息页手动兑换：10 金币→1 灵石 / 1 灵石→9 金币）；会员可开启书籍文件云同步（腾讯云 COS，预签名 URL 直传直取、按用户目录隔离，临时凭证不出后端，上传/下载前经 auth 配额预检）；会员支付页仅非微信小程序端展示（平台虚拟支付合规）。
- **账号体系**：微信一键登录（小程序）、用户名/邮箱账号密码登录与注册、找回密码、App 端指纹登录（Android/鸿蒙凭证经系统密钥库加密保存）；auth.wuzuniao.com 统一认证，无足鸟系列产品多端通用；Web 端跨子域 SSO 免重复登录；站内信与公告直连 auth。

---

## 技术栈

| 层级 | 技术 | 说明 |
|------|------|------|
| 前端 | uni-app x（UTS，Vue 语法） | 微信小程序 / H5 / Android / iOS / 鸿蒙跨端 |
| 前端 | Pinia（Android 端经 x-pinia-s）/ SCSS + 设计令牌 | 状态管理 / 样式（`DESIGN_bai.md` 为唯一真源） |
| 后端 | FastAPI（异步） | RESTful API |
| 后端 | SQLAlchemy / Pydantic | ORM（asyncmy 驱动）/ 数据校验 |
| 后端 | PyJWT / cryptography | RS256 令牌本地验签（JWKS 公钥 + 撤销增量同步） |
| 后端 | pypinyin / OpenCC | 古诗词逐字注音 / 简繁转换（导入脚本与词典接口） |
| 对象存储 | 腾讯云 COS | 书籍文件云同步（永久密钥仅存后端，预签名 URL 直传直取） |
| 认证服务 | auth（独立项目，auth.wuzuniao.com） | 用户账户体系：注册/登录/令牌签发，本服务持 JWKS 公钥本地验签 |
| 数据库 | MariaDB 12.3 (LTS) | 业务库 `wuzuniao_bai`（阅读/活动/会员/字典/古诗词；用户数据由 auth 认证服务持有） |
| 部署 | Docker | 共享基础设施（MariaDB/Nginx 容器多项目复用）+ 项目专属 FastAPI 容器 |

---

## 项目结构

```
bai/
├── backend/                # 后端（FastAPI）
│   ├── app/
│   │   ├── api/v1/         # 路由（books / reading / preferences / activity / membership / cos / share-covers / dictionary / poems / users）
│   │   ├── core/           # 配置 / 数据库 / auth 对接（JWKS 验签+撤销同步+配额预检）/ 安全 / 依赖注入
│   │   ├── models/         # SQLAlchemy 数据模型（阅读 / 奖励 / 字典 / 古诗词）
│   │   ├── schemas/        # Pydantic 请求/响应 Schema
│   │   ├── services/       # 业务逻辑（阅读 / 奖励 / 会员 / COS / 字典 / 古诗词 / 转发封面）
│   │   ├── utils/          # 日志 / 时区等通用工具
│   │   └── main.py         # 应用入口（含令牌撤销同步与转发封面清理后台任务）
│   ├── scripts/            # 数据管线（古诗词 import_poetry.py / 字典 import_dictionary.py / 货币导出 export_coins.py）
│   ├── sql/                # 数据库初始化 SQL（create_bai_db.sql）
│   └── .env.example        # 环境变量模板
├── frontend/               # 前端（uni-app x，HBuilderX 标准布局，无 src 层）
│   ├── api/                # 接口封装（reading / poem / dictionary / announcement）
│   ├── components/         # 可复用组件（按业务域分组：reader / selection / form / list / common）
│   ├── pages/              # 主包（index）+ 分包（reading：书架/阅读/统计/活动/笔记；user：登录/设置/会员等）
│   ├── stores/             # 状态管理（user）
│   ├── utils/              # 通用工具（请求 / 布局画布 / 设计令牌 / 阅读数据层 / 认证 Cookie / 指纹 / 分享封面 等）
│   ├── uni_modules/        # 原生插件（wz-tts 听书 / wz-pdf-view PDF / wz-text-layout 鸿蒙排版 / wz-biometric-vault 指纹保险箱 / wz-webview-bridge / x-pinia-s）
│   ├── static/             # 静态资源与第三方库（epub / md / docx / kindle / web 等）
│   ├── scripts/            # CLI 构建入口（run-uni.js）与 UTS 依赖重排工具（reorder-uts.mjs）
│   └── manifest.json       # 应用配置（版本 / 平台 / 路由）
├── scripts/                # 运维脚本（deploy.sh 部署 / backup_db.sh 数据库备份）
└── DESIGN_bai.md           # 设计令牌（颜色 / 字体 / 圆角 / 间距）
```

---

## 配置

**后端**：复制 `backend/.env.example` 为 `backend/.env`，字段与 `app/core/config.py` 一一对应，涵盖数据库、auth 对接（`AUTH_*`，含服务间令牌与配额预检超时）、微信小程序凭证、腾讯云 COS（`COS_*`）、转发封面临时存储（`SHARE_COVER_*`）、接口文档开关与 CORS。

**前端**：配置集中在 `frontend/utils/config.uts` 常量模块（HBuilderX 不加载 `.env`，以常量模块保证多端构建一致）：`AUTH_BASE_URL`、`API_BASE_URL`、`AUTH_CLIENT_ID`、`WX_APPID`、`AGREEMENT_URL`、`PRIVACY_URL`；开发地址按平台分档（H5/小程序/iOS 连 `localhost`，鸿蒙模拟器 `10.0.2.2`，Android 模拟器 `172.16.1.2`），生产为 `https://bai.wuzuniao.com` 与 `https://auth.wuzuniao.com`。该文件提交 Git，严禁写入密码/密钥。

**数据库**：本服务仅连接业务库 `wuzuniao_bai`（阅读/活动/会员/字典/古诗词）；用户账户与认证数据由 auth 认证服务持有，本服务需要用户信息时经 auth 的 `/internal/*` 服务接口查询。初始化 SQL 位于 `backend/sql/create_bai_db.sql`（幂等可重放；后续结构变更追加 `backend/sql/add_*.sql` 并同步回填建库脚本）。字典与古诗词数据分别经 `backend/scripts/import_dictionary.py`、`backend/scripts/import_poetry.py` 导入（数据源与用法见脚本头注释）。

---

## API

所有接口前缀 `/api/v1`，统一响应格式：

```json
{ "code": 0, "msg": "success", "data": { } }
```

主要模块：书籍（`/books`，含笔记/书签/卡片样式）、阅读（`/reading`，含时长上报与排行）、偏好（`/preferences`）、活动（`/activity`，签到/补签/奖励/资产含灵石）、会员（`/membership`）、对象存储（`/cos`，会员守卫 + 配额预检）、转发封面（`/share-covers`）、字典（`/dictionary`，公共只读）、古诗词（`/poems`，公共只读随机/按虚拟书还原）、用户（`/users`，登录态校验）。受保护接口一律 `Authorization: Bearer <access_token>`，令牌由 auth 认证服务（`https://auth.wuzuniao.com`）签发，本项目后端经 JWKS 公钥本地验签（RS256）、不自行签发令牌。用户认证接口（注册/登录/资料）由 auth 认证服务提供，前端直连。完整接口见 Swagger UI：`http://localhost:11001/docs`（`DOCS_ENABLED` 控制，生产关闭）。

---

## 本地开发

前置：本地先启动 auth 认证服务（端口 11000，独立项目见其仓库 README）——本项目后端启动不依赖 auth 就绪（JWKS 拉取失败自动回退磁盘缓存），但登录联调需要。

```bash
# 后端（默认 11001，可传端口参数覆盖，如 python run.py 11011）
cd backend
pip install -r requirements.txt
python run.py

# 前端（Windows 下须 --force 安装：devDependencies 含 Linux 平台二进制，裸装直接中止）
cd frontend
npm install --force
node scripts/run-uni.js dev h5             # H5 开发
node scripts/run-uni.js build h5           # H5 生产构建
node scripts/run-uni.js build mp-weixin    # 微信小程序（产物 unpackage/dist/build/mp-weixin，导入微信开发者工具上传）
node scripts/run-uni.js harmony            # 鸿蒙编译+安装+运行（默认 DevEco 模拟器 127.0.0.1:5555，经 HBuilderX 内置管线）
```

首页随机诗词与划词词典依赖数据导入（在 backend 目录执行）：`python scripts/import_dictionary.py --source-dir <数据目录>`、`python scripts/import_poetry.py --round all --source-dir <数据目录>`（数据源清单与分轮次用法见脚本头注释）。

---

## 部署

生产架构为「**共享基础设施 + 项目专属后端**」，部署配置集中在 `/opt/deploy`（git 仓库仅存源码）：

- **共享基础设施**（无项目前缀，多项目复用）：`mariadb` 与 `nginx` 容器（nginx 统一承载各项目站点与 H5 静态资源）、`wuzuniao.com` 泛域名证书（acme.sh 自动续期，覆盖全部子域）、数据库数据与统一备份
- **本项目**（`/opt/deploy/bai`）：`bai-backend` 专属容器，经 external 网络访问共享 MariaDB；对外经 nginx `https://bai.wuzuniao.com`（443）反代，H5 静态资源经 `/h5/` 路径访问（根路径保留给 Web 端）

部署只需一条命令（脚本幂等：生成 Dockerfile、compose 与 nginx 站点配置、初始化业务库与专用用户 `bai_backend`、生成 `.env`、构建 H5——前端源码无更新且产物已存在则跳过）：

```bash
git clone git@github.com:wuzuniao/bai.git && cd bai
bash scripts/deploy.sh
```

> **部署顺序**：先部署 auth 认证服务（独立项目，见其仓库 README），再部署本项目；本项目 `.env` 的 `AUTH_*` 须与 auth 侧配置一致。

常用运维：

```bash
cd /opt/deploy/bai && docker compose ps    # 本项目后端
cd /opt/deploy && docker compose ps        # 共享基础设施（mariadb / nginx）
```

数据库备份由 `scripts/backup_db.sh` 承担（生产 crontab 每周一 01:00 执行，备份至 `/opt/deploy/data/backup_sql`，仅保留最近 12 份）。

---

## 常见问题（FAQ）

### 这是什么应用？
无足鸟古诗词学习助手是一款免费、开源的阅读应用：首页以注音诗词卡片呈现古诗词学习场景（内置原创《无题》+ 随机古诗词），书架支持导入 txt/PDF/EPUB/Markdown/DOCX/MOBI/AZW3 长文深度阅读（划线、想法、书签、划词词典、听书、分享），并以时长统计、排行榜与签到/奖励激励坚持阅读。

### 支持哪些平台？
微信小程序（主要）、H5 网页、Android/iOS App、鸿蒙（HarmonyOS）App。同一套 uni-app x 代码跨端运行；PDF 导入仅 App 端支持；PDF/EPUB/Markdown/DOCX/MOBI/AZW3 的原版富文本阅读仅 App 与 H5 支持（微信端走文本模式，PDF 经 `wx.openDocument` 打开）；听书支持 App 三端与 H5（微信端不接入）。

### 数据安全吗？
传输全程 HTTPS；登录令牌由独立认证服务签发，本项目仅持公钥本地验签、不碰用户密码；COS 永久密钥仅存后端 `.env`，前端只持预签名 URL（临时凭证不出后端）；App 端指纹登录凭证在 Android/鸿蒙经系统密钥库（Keystore/HUKS）加密保存。支持自行部署，数据完全掌握在自己手中。

### 我的书存在哪里？
书籍正文只存设备本地（App 沙盒 / Web 端 IndexedDB），云端仅存元数据；会员可开启云同步，将书籍文件存入对象存储（按用户目录隔离）。

### 开源协议？
GNU GPLv3，开源地址 https://github.com/wuzuniao/bai 。

---

## 项目文档

| 文档 | 说明 |
|------|------|
| [AGENTS.md](AGENTS.md) | AI 编程执行规范（先思考后编码 / 极简主义 / 手术式修改） |
| [项目规范.md](项目规范.md) | 固定项目技术规范（技术栈 / 编码规范 / API 设计 / 环境配置 / Git） |
| [DESIGN_bai.md](DESIGN_bai.md) | 设计令牌唯一真源（颜色 / 字体 / 圆角 / 间距） |

---

## 许可证

本项目基于 [GNU General Public License v3](LICENSE) 开源。
