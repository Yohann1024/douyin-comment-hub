# douyin-comment-hub · 抖音多账号管理台

> [!WARNING]
> **本项目已基本不可用（2026-12-05）。** 抖音开放平台在服务端下线了大部分接口，调用统一返回 `err_no=28001056 该能力API已下线，不再支持调用`。`douyin-open-cli` 1.0.12 也已删除对应命令，只剩登录授权、作品列表、作品文案和收藏列表。
>
> 已失效：评论列表与回复、发评论、发作品、搜索、观看/评论/搜索/直播历史、喜欢/关注/互关、用户资料与粉丝数、作品详情、AI 分身。旧版 CLI 同样被服务端拒绝，回退版本无效。
>
> 因此本管理台的评论管理、自动回复、搜索、历史、发作品等核心功能都无法使用，账号也可能被误显示为「掉线」（续期依赖的用户资料接口已下线）。仓库保留作参考，暂不维护；如抖音恢复接口再更新。演示模式（`python3 scripts/demo.py`）仍可运行，只用假数据。

在一个本机网页里统一管理多个抖音号：**看评论、回评论、发作品、搜索、看历史**，不用来回切账号。界面仿抖音网页版。

底层是官方的[抖音开放 CLI](https://lf-aihub.douyinpic.com/obj/developer/douyin-open-cli/douyin-open-cli-installation-guide.md)（`douyin-open-cli`），本项目只是给它套了一层多账号的网页和 HTTP 接口。纯 Python 标准库 + SQLite，没有第三方依赖，没有构建步骤。

![评论管理：所有账号的评论按作品汇总](docs/comments.png)

| 搜索 | 发作品 | 历史 |
|---|---|---|
| ![搜索](docs/search.png) | ![发作品](docs/publish.png) | ![历史](docs/history.png) |

![自动回复规则](docs/auto.png)

<sub>截图来自演示模式（`python3 scripts/demo.py`），里面的账号和内容都是假数据。</sub>

> 非官方项目，与抖音 / 字节跳动无关。请遵守抖音开放平台和 CLI 的使用协议，风险自负。

## 功能

| 模块 | 能做什么 |
|---|---|
| **多账号** | 网页里扫码加号、重新登录、移除；每个号独立登录目录；令牌快过期自动续期，掉线时系统通知 + 网页提示 |
| **评论** | 所有号的评论按作品汇总；待处理 / 全部、最新 / 最热、搜索；回复、回复楼中楼、作者发评论；标为已处理、整条作品一键已处理 |
| **AI 代办** | 聊天框里写任务（「找出 XX 号最近十条视频里点赞高的，分析下」），由**你自己的 agent**（WorkBuddy、Claude Code 等）领走执行，结果回写到聊天框。管理台不内置大模型 |
| **自动回复** | 按规则处理新评论：命中关键词 / 正则 → 用模板回复（多条随机、支持 `{昵称}`），或不回复并标为已处理；默认关闭，只处理开启后的新评论，每号每小时限量，同一人 24 小时只回一次，有执行记录 |
| **发作品** | 拖入视频、写描述、选封面（默认 / 视频某一帧 / 上传图片）、可见范围、是否允许下载；一次发到多个号，后台排队，失败可重试 |
| **我的** | 喜欢、收藏、关注、互关 |
| **搜索** | 综合 / 视频 / 图文 / 用户，排序和时间筛选 |
| **历史** | 看过的视频、看过的直播、发过的评论、搜索记录 |
| **播放** | 作品封面点一下就播：视频用抖音官方内嵌播放器，图文用内置图片浏览器 |
| **AI 分身** | 每个号的评论 / 私聊 / AI 聊天场景开关（分身需先在 CLI 里创建并同意协议） |
| **缓存** | 读接口全部走本地缓存：先秒开上次结果，后台刷新；启动时预热常用页面；重启不丢 |

**做不到**（开放接口没有）：删除 / 点赞 / 置顶评论、读私信、播放量和完播率、以图搜索。

## 快速开始

需要：Python 3.9+、已安装 `douyin-open-cli`。macOS / Linux 实测可用；Windows 已适配但还没在真机上测过，遇到问题欢迎提 issue。

```bash
git clone https://github.com/Yohann1024/douyin-comment-hub.git
cd douyin-comment-hub
./start.sh          # Windows 用 start.bat
```

浏览器打开 http://127.0.0.1:8790/ ，点左上角 ＋ 扫码添加账号（先在手机抖音里切到要加的号），然后点 ⟳ 同步。

- 已经用 `douyin-open-cli auth login` 登录过的号会作为「默认账号」自动出现。
- 第一次同步会拉取所有作品的评论，较慢；之后每 15 分钟增量同步。

### 先看看效果（不需要抖音账号）

```bash
python3 scripts/demo.py
```

打开 http://127.0.0.1:8791/ 。演示模式用假数据冒充 CLI，服务端代码不变，数据放在临时目录；也适合在没有账号的机器上对接 HTTP 接口。

### 配置（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `HUB_PORT` | `8790` | 监听端口（只监听 `127.0.0.1`） |
| `HUB_AUTO_SYNC_MIN` | `15` | 自动同步评论的间隔（分钟），`0` 关闭 |
| `HUB_TOKEN` | 每次启动随机 | 接口令牌。集成到其他程序时设一个固定值 |
| `HUB_CLI` / `HUB_ACCOUNTS_DIR` / `HUB_DATA` | 见上文默认路径 | CLI 路径、账号登录目录、数据目录 |

## 接上你自己的 AI agent

管理台不内置大模型，谁的 agent 连着谁干活。agent 需要能在这台电脑上执行命令。

1. 把 `skills/douyin-hub/` 装到你的 agent 里（支持 Skill 的直接装；不支持的把 `SKILL.md` 内容给它当说明）。
2. 启动管理台（`./start.sh`）。本机 agent 不用配令牌，`scripts/hub.py` 会自动读取。
3. 两种用法：
   - **直接对 agent 说**：「看看 XX 号最近十条视频哪些点赞高」——它用 `scripts/hub.py` 查数据、回答你。
   - **用网页里的「AI 代办」**：对 agent 说「处理管理台的代办」，它会一直领任务；之后你在网页聊天框里写任务就行。

```bash
python3 scripts/hub.py get /api/works account=default status=all limit=10   # 查数据
python3 scripts/hub.py next --wait                                          # 领一条代办
python3 scripts/hub.py reply 12 result.md                                   # 回写结果（Markdown）
```

Skill 里写明了规则：查数据随便查；回复评论、发作品这类会公开的操作，agent 要先把内容给你看、得到同意再做。

## 集成到你自己的产品

服务就是一组本机 JSON 接口，网页只是其中一个调用方。固定令牌启动：

```bash
HUB_TOKEN=your-secret ./start.sh
```

所有 `/api/*` 请求带请求头 `X-Hub-Token: your-secret`。`account` 是账号 key（`default` 或 `~/.douyin-accounts/` 下的目录名），从 `/api/accounts` 拿。

```bash
curl -H 'X-Hub-Token: your-secret' http://127.0.0.1:8790/api/accounts
```

### 读

| 接口 | 主要参数 | 返回 |
|---|---|---|
| `GET /api/accounts` | – | 账号列表：昵称、头像、粉丝、登录状态、待处理评论数、同步进度 |
| `GET /api/works` | `account`(可多个) `status=pending\|all` `q` `offset` `limit` | 作品列表：封面、文案、点赞 / 评论 / 分享 / 收藏、待处理数 |
| `GET /api/comments` | `account` `aweme_id` `status=pending\|done\|all` `sort=new\|hot` `include_own` `q` `offset` `limit` | 一级评论（来自本地库） |
| `GET /api/groups` | 同上，另有 `per` | 按作品分组的评论 |
| `GET /api/replies` | `account` `aweme_id` `cid` `cursor` | 某条评论的楼中楼（实时） |
| `GET /api/search` | `account` `type=all\|video\|image\|users` `keyword` `sort` `publish_time` `cursor` `search_id` | 搜索结果 |
| `GET /api/mine` | `account` `kind=likes\|favorites\|following\|mutuals` `cursor` | 喜欢 / 收藏 / 关注 / 互关 |
| `GET /api/history` | `account` `kind=video\|live\|comment\|search` `days` `cursor` | 历史记录 |
| `GET /api/images` | `account` `id` | 图文作品的图片地址 |
| `GET /api/avatar` | `account` | AI 分身是否存在、已开通的场景 |
| `GET /api/publish/list` | – | 发布记录和进度 |
| `GET /api/chat` | – | AI 代办的对话和任务状态、是否有 agent 在线 |
| `GET /api/agent/next` | [`wait` ≤25 秒长轮询] [`agent` 名字] | agent 领下一条代办，附最近对话和账号列表 |
| `GET /api/auto` | – | 自动回复：总开关、每小时上限、规则列表、最近 100 条执行记录 |

带缓存的读接口（search / mine / history / images / avatar / replies）会在结果里附 `_cached_at`（时间戳）和 `_stale`（是否正在后台刷新）；加 `refresh=1` 强制拿最新。

### 写（都会真实作用到抖音账号）

| 接口 | JSON 参数 | 说明 |
|---|---|---|
| `POST /api/reply` | `account` `aweme_id` `cid` `text` [`reply_to`] | 回复评论；`reply_to` 为楼中楼里被回复那条的 id |
| `POST /api/comment` | `account` `aweme_id` `text` | 以作者身份在自己作品下发评论 |
| `POST /api/handled` | `cids[]` `handled` | 标记已处理（只改本地） |
| `POST /api/sync` | [`accounts[]`] [`full`] | 触发同步 |
| `POST /api/publish/file` | 请求体为文件原始字节；请求头 `X-Filename`(URL 编码) `X-Kind=video\|cover` | 把文件存到本机，返回 `upload_id` |
| `POST /api/publish/submit` | `accounts[]` `upload_id` `text` [`cover_upload_id`] [`cover_tsp`] [`private_status` 0 公开 / 1 自己 / 2 好友] [`no_download`] | 加入发布队列 |
| `POST /api/publish/retry` | `id` | 重试明确失败的发布 |
| `POST /api/chat` | `text` [`account`] | 写一条代办 |
| `POST /api/agent/reply` | `id` `text` [`done=false` 表示只是进度] | agent 回写结果 |
| `POST /api/auto/settings` | [`enabled`] [`hourly_cap`] | 自动回复总开关和上限；打开时记下时间，只处理之后的新评论 |
| `POST /api/auto/rule` | [`id`] `name` `enabled` `accounts[]` `match=keywords\|regex\|any` `patterns[]` `action=reply\|skip` `templates[]` | 新建 / 修改规则 |
| `POST /api/auto/rule/delete` · `/move` | `id` [`dir=up\|down`] | 删除、调整顺序（从上到下，命中第一条即停） |
| `POST /api/auto/test` | `account` `text` | 试算一条评论会命中哪条规则，不发送 |
| `POST /api/avatar/biz` | `account` `biz=comment\|format\|im_doppe_single_chat` `on` | 开关分身场景 |
| `POST /api/login/start` → `GET /api/login/qr?key=&t=` → `POST /api/login/complete` | `key`(重登时) | 扫码登录三步：拿二维码、显示图片、轮询结果 |
| `POST /api/accounts/remove` | `key` | 退出并移除账号 |

写操作遇到「结果不确定」（超时等）时不会自动重试，接口会返回错误，请先核对再决定是否重发。

## 工作方式

```
浏览器 / 你的程序 ──HTTP──▶ server.py ──子进程──▶ douyin-open-cli ──▶ 抖音开放接口
                              │
                              └─ SQLite（data/hub.db）：评论、作品、已处理标记、缓存、发布记录
```

- **多账号**：每个号一个登录目录 `~/.douyin-accounts/<key>`，调用 CLI 时通过 `DOUYIN_OPEN_CLI_AUTH_DIR` 指定；`default` 用 CLI 的默认登录（macOS 钥匙串）。`scripts/dyacct` 是同样思路的命令行小工具：`dyacct <key> video list`。
- **令牌**：访问令牌约 6 小时过期，CLI 调用时自动续期；服务每 10 分钟检查一次并提前续。续期凭证失效才需要重新扫码。
- **缓存**：读接口结果存 SQLite，过期后先返回旧数据并后台刷新；打开某页时预取同页其他分类；启动和每 10 分钟预热一次。

## 数据和安全

- 只监听 `127.0.0.1`，校验 Host 和令牌。不要把端口暴露到公网或反向代理出去。
- `~/.douyin-accounts/` 里是**未加密**的登录凭证；`data/` 里有评论缓存和待发布的视频。两者都不要提交、不要外传（`data/` 已在 `.gitignore`）。
- 所有号共用这台机器的设备信息，同一设备登很多号是否触发抖音风控未知。

## 已知限制

- 部分账号的作品会被隐私设置过滤：作品没有封面和文案，但评论照常可看可回。
- 「已回复」靠评论自带的回复预览和本服务发出的回复判断；在 App 里回过但没识别到的，展开回复后会自动更新。
- 搜索历史的关键词是加密的，只能看到时间和方式。
- 互关好友只有同样授权过该应用的人才返回详情。
- 掉线的系统通知目前只支持 macOS。

## License

MIT
