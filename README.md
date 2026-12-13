# X 点赞媒体归档器（后台常驻服务 + 画廊 Web 控制台）

一个在本地或局域网 Windows 主机上常驻运行的归档服务：自动抓取你 X（原 Twitter）账号点赞列表中的高清原图（`name=orig`）与最高码率 MP4 视频，按发帖人归档到本地目录，并提供深色画廊风格的 Web 管理与媒体浏览控制台。

## 下载与安装

从 [Releases](https://github.com/OsakiYuta/x-likes-media-archiver/releases) 下载 Windows x64 发布包，解压后在该目录打开 PowerShell：

```powershell
.\install_task.ps1
```

安装脚本会注册计划任务 `XLikesMediaArchiverService`（S4U 主体 + 开机触发，**无需登录桌面即可运行**），并尝试放行专有/域网络的 TCP `8765`。安装完成后访问 `http://127.0.0.1:8765/`。程序需要本机已安装 Google Chrome 或 Microsoft Edge。

开机启动也可以随时在 **同步台 → 开机自动启动** 开关或托盘右键菜单中开启/关闭，两者操作的是同一个计划任务。

## 核心特性

- **后台常驻 + 子进程隔离**：主服务负责 HTTP 控制台与定时调度；以 S4U 计划任务运行时不需要登录桌面。每次同步、Cookie 导入、校验与备份都在独立子进程中执行，支持整轮超时强杀进程树，不会拖垮后台调度。
- **托盘常驻**：登录桌面时托盘显示程序图标，右键可打开控制台、切换开机启动或退出；无桌面会话时托盘自动降级，HTTP 服务不受影响。
- **抗反爬与节流策略**：
  - 调用系统已安装的 Chrome/Edge 时移除 `--enable-automation`、启用 `--disable-blink-features=AutomationControlled`、注入隐藏 `navigator.webdriver`，并随机化视口、动态同步真实 UA（去除 `HeadlessChrome` 标记）与分段 `mouse.wheel` 拟人滚轮滚动。
  - 区分 `auth_token`（`httpOnly`）与 `ct0`（非 `httpOnly`、`SameSite=Lax`）等真实 Cookie 属性。
  - 支持基准间隔（60–360 分钟，默认 90 分钟）+ `±25%` 随机抖动 + 夜间静默窗口（默认 `01:00–08:00`）。
  - 日常同步启用**连续旧帖早停**（默认遇到连续 10 条已完整归档且本地文件存在的帖子即停滚，无新点赞时仅 1 次请求、零翻页）；需要全量或穿透断层时可使用手动 **深度补扫…**。
- **风控熔断与 Webhook 告警**：GraphQL 返回 `429`/`401`/`403`/错误码 `32`/`63`/`64`/`88`/`239`/`326`，或媒体 CDN 返回 `429`/`401` 或连续 2 次 `403` 时，后台服务立即暂停自动同步并落盘告警横幅，同时支持通过通用 Webhook（自动适配飞书、钉钉、企业微信、Discord、Bark 与标准 JSON）推送通知。
- **可靠去重与可迁移路径**：
  - SQLite（`x_likes_archive.db`，Schema v5）以相对路径记录媒体文件（同时向后兼容历史绝对路径），支持跨盘符迁移归档目录。
  - 媒体通过 `.part` 临时文件原子落盘，瞬时网络超时/5xx 自动退避重试；`404`/`410` 标记为永久失效（`gone`）不再反复重试；可重试失败项点击 **重试失败项** 时直接走 CDN，不再额外访问 `x.com`。
- **画廊 Web 控制台（四个页面）**：
  - **同步台**：日常增量同步 / 深度补扫 / 取消任务、实时 SSE 日志终端、Cookie 导入、调度与反爬策略、代理与 Webhook 测试、局域网访问密码、开机自动启动。
  - **画廊**：防抖搜索、**作者星标收藏与筛选**、6 种排序（星标优先 / 最近归档 / 媒体最多 / 帖子最多 / 最早归档 / **随机漫步**）、**流式无限滚动加载 + 快速跳页**、2×2 缩略图拼贴卡片；进入作者页可按全部/图片/视频筛选、编辑备注、流式加载、快速跳页、全屏灯箱看图与 HTTP Range 视频拖动播放。
  - **运行记录**：累计统计指标与每次运行明细（含早停省流标记、新增/跳过/失效/失败计数）。
  - **维护中心**：区分「可重试失败」与「永久失效 404」管理、数据库备份/恢复（常规备份保留最近 10 份，恢复前自动创建保护快照并保留最近 5 份）、离线 SHA-256 完整性校验。

## 从源码运行

```powershell
py -m pip install -r requirements.txt
py main.py
```

默认监听 `0.0.0.0:8765`，启动后会自动打开 `http://127.0.0.1:8765/`；同一局域网下的其他设备可通过 `http://<主机局域网IP>:8765/` 访问。访问密码可选，适合需要保护控制台的部署。如需静默后台启动不弹出浏览器：

```powershell
py main.py --service
```

在控制台 **同步台** 依次配置：
1. 填写 **本地归档目录** 与 **X 用户名（不带 `@`）**，点击 **保存全部设置**。
2. 选择登录方式（二选一，随时切换）：
   - **手动粘贴 Cookie**：点击卡片内的 **导入 Cookie**，按弹窗步骤从常用浏览器的 DevTools 复制 `x.com` 请求头中的完整 `Cookie:` 值粘贴导入。
   - **从 Firefox profile 自动读取**：填写该 profile 的绝对路径（例如 `C:\Users\<用户>\AppData\Roaming\Mozilla\Firefox\Profiles\<xxxx>.default-release`），点击卡片内的 **读取并校验**。程序会复制 `cookies.sqlite`、`-wal`、`-shm` 到临时目录读取，原库不会被修改；每次同步前都会重新读取，登录态失效后只要在 Firefox 重新登录 `x.com`，约 1 分钟内自动恢复，无需重启。
3. 点击 **日常增量同步** 验证首次抓取后，即可开启 **开启后台定时增量同步**，并按需打开 **开机自动启动**。

> Firefox 模式下首次同步会自动校验并绑定 profile 里的账号；若 profile 登录的是另一个账号，程序会拒绝归档并在界面提示。

## Windows 打包

构建独立发布目录（含 Web 静态资源、`icon.ico` 与任务计划脚本）：

```powershell
py -m pip install -r requirements-build.txt
.\build_windows.ps1
```

将生成的整个 `dist\XLikesMediaArchiver\` 文件夹拷贝到目标 Windows 主机，然后以当前用户在 PowerShell 中进入该目录执行 `.\install_task.ps1`。卸载任务计划与防火墙规则：

```powershell
.\uninstall_task.ps1
```

> 运行依赖：目标主机需安装 Google Chrome 或 Microsoft Edge，程序会自动以无头模式调用系统浏览器内核，无需额外下载 Playwright 浏览器。

## 图标

图标源文件为 `X媒体下载器图标.png`，`.\build_windows.ps1` 会调用 `generate_icon.py` 生成唯一的 `icon.ico`。该文件既作为 EXE 图标，也会被打包到发布目录根下，供托盘与浏览器 favicon 复用。仓库中不再保留其它衍生的 `.ico` / 预览图。

## 输出目录布局

```text
你选择的归档目录/
  x_likes_archive.db             # SQLite 去重与索引数据库，请保留
  .x_likes_archive.lock          # 运行时互斥锁，请勿手动编辑
  backups/                       # 数据库备份（自动保留最近 10 份）
    x_likes_archive_20261129_180000.db
  显示名 (@publisher)/
    20261129_188888888_01.jpg
    20261129_188888888_02.mp4
    188888888.json
```

## 说明

本项目与 X Corp. 无隶属或授权关系。使用者需要自行确保账号、数据下载和使用方式符合所在地法律及 X 的服务条款。

## License

[MIT](LICENSE)
