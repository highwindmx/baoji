# 宝记（Baoji）

> 局域网宝宝成长记录系统 —— 喂养、睡眠、尿布、生长曲线、健康、事件、照片墙，一个页面全搞定。

为家庭场景设计的单宝宝记录应用：部署在家里的常开电脑上，手机 / 平板 / 电脑浏览器扫码即用，数据 100% 自持（SQLite 单文件 + 本地媒体归档），不经过任何云端。

## 功能特性

-   **喂养**：会话制记录（一场可含母乳/奶粉/混合多种奶），日总览 7 天折线图（奶量柱状 + 次数曲线）
-   **睡眠**：起止时间记录，7 天时长趋势
-   **尿布**：类型 / 便便描述 / 拍照存证，按日切换总览
-   **生长曲线**：WHO 儿童生长标准 LMS 百分位（3/15/50/85/97），跟随宝宝性别，支持缩放与悬停查值
-   **健康**：体温监测（曲线）→ 疫苗（国家免疫程序 + 一键登记 + 未来接种提醒）→ 用药（下次服药提醒）
-   **事件**：成长事件时间轴，未来日期事件自动转为概览提醒，可配图 / 配视频
-   **照片墙**：独立照片页，九宫格 + 全屏播放器（桌面左右箭头 / 移动端滑动翻页）
-   **概览**：今日统计、DOL 天数横幅、最近生长、未来 7 天提醒一屏尽览
-   **数据导出 / 导入**：Excel 9 分表导出 + 中文 PDF 报告；导入按内容**自动去重**，重复导入安全
-   **媒体归档**：`uploads/<宝宝名>/<日期>/event|diaper/` 按类型归档，每文件配同名 JSON 说明，支持本地手工拷贝 + 一键扫描重建索引
-   **移动端适配**：底部导航、防溢出布局、触屏翻页
-   **自动备份**：SQLite backup API 时间戳备份，超期自动清理

## 系统要求

-   Windows 10/11（其他平台自行适配启动脚本即可）
-   [uv](https://docs.astral.sh/uv/)（Python 解释器由 uv 按 `.python-version` 自动安装，无需单独装 Python）
-   浏览器（Chrome / Edge / Safari，含移动端）

## 构建命令

```bat
:: 1. 同步虚拟环境（自动创建 .venv 并按 uv.lock 安装依赖）
uv sync

:: 2. 配置口令（首次运行前）
copy .env.example .env
:: 编辑 .env，把 BABYWEB_ADMIN_PWD / PARENT_PWD / NANNY_PWD 三个角色口令改成强口令

:: 3. 启动
start.bat
```

> 依赖真源为 `pyproject.toml` + `uv.lock`（requirements.txt 仅为兼容保留）。改依赖：编辑 pyproject.toml 后 `uv sync`（或 `uv add <pkg>`）。

启动后终端会打印局域网访问地址，手机连同一 Wi-Fi 即可打开；首启自动创建默认宝宝档案。

### 命令行参数

| 参数 | 说明 |
| --- | --- |
| --port 0 | 自动分配空闲端口 |
| --host 127.0.0.1 | 仅本机访问 |
| --no-auth | 关闭口令验证（仅限可信局域网） |

环境变量 `.env` 亦可配置同样内容（`BABYWEB_ADMIN_PWD` / `BABYWEB_HOST` / `BABYWEB_PORT` / `BABYWEB_NOAUTH` / `BABYWEB_VERSION` / `BABYWEB_EVENT_SOURCE`），详见 `.env.example`。

> 历史变量 `BABYWEB_PASSWORD` 已废弃：一旦设置了 `BABYWEB_ADMIN_PWD`，它就完全失效（用旧口令登录一律 401），仅在未设 `ADMIN_PWD` 时作为管理员口令兜底。不建议再保留它。

## 多口令角色（RBAC）

不同口令对应不同角色，登录后由**服务端**签发带角色的签名 token（`base64(role).hmac`），所有权限判定都在后端执行——前端隐藏按钮只是体验层，不是安全边界。

| 角色 | 口令变量 | 可见内容 | 可录入 | 照片 | 设置/导出 |
| --- | --- | --- | --- | --- | --- |
| 管理员 `admin` | `BABYWEB_ADMIN_PWD` | 全部 | ✅ | ✅ 上传/删除 | ✅ |
| 父母 `parent` | `BABYWEB_PARENT_PWD` | 全部 | ❌ 完全只读 | ✅ 可看不可改 | ❌ |
| 保姆 `nanny` | `BABYWEB_NANNY_PWD` | 除照片墙、事件页配图外全部 | ✅ | ❌ | ❌ |

保姆的“看不到照片”是三层拦截，直接猜 URL 也拿不到：

1. `GET /api/photos` → 403（照片墙数据源）；
2. `/media-thumb`、`/media-mid`、`/media-poster` 对 `event/` 路径 → 403；
3. `/static/uploads/…/event/…` 原图与原视频 → 403（中间件兜底，`<img>`/`<video>` 无法带请求头，故 token 走查询参数 `?tok=`）。

尿布 / 健康记录里的照片**不受影响**，仍走 `diaper/` 路径正常展示。

自检脚本（服务需已启动，口令从 `.env` 读取）：

```bash
.venv/Scripts/python tools/rbac_check.py http://127.0.0.1:8000
```

> 未设置 `BABYWEB_ADMIN_PWD` 时，向后兼容沿用旧单口令 `BABYWEB_PASSWORD` 作为管理员口令；**一旦设置了 `ADMIN_PWD`，旧口令立即失效**（详见上方废弃说明）。
> 公网暴露前请务必把三个口令都改长。

## 使用说明对照表

| 页面 | 功能要点 |
| --- | --- |
| 概览 | 今日统计、最近生长、未来 7 天提醒（疫苗 / 用药 / 未来事件） |
| 喂养 | 新增一场 → 选类型填奶量（可多种混合）；图表查看 7 天趋势 |
| 睡眠 / 尿布 / 体温 / 用药 | 各自新增 + 日切换总览 + 历史列表（分页加载） |
| 生长 | 新增体重 / 身高 / 头围 → 曲线对照 WHO 百分位，标准随「设置」里性别联动 |
| 健康 | 疫苗页含免疫程序表：缺种一键登记、取消登记、自定义待办 |
| 事件 | 时间轴展示；新增可挂多图 / 视频；未来日期自动提醒 |
| 照片 | 全量媒体九宫格 + 全屏播放器 |
| 设置 | 宝宝信息、Excel 导入（自动去重）/ 导出、媒体扫描重建索引 |
| 工具 | 命令 |
| --- | --- |
| 数据库备份 | python tools/backup_db.py --keep 14（保留 14 天，超出自动清理） |
| 数据导出 | 设置页「导出 Excel / PDF」按钮 |
| 数据导入 | 设置页「导入 Excel」，按内容去重、只追加不覆盖 |
| 冒烟自检 | python tools/smoke_test.py（隔离目录起服，不碰真实数据） |

> **数据安全**：`data/baby.db`（SQLite WAL）与 `static/uploads/` 是全部私有数据，请定期备份且不要提交到公开仓库（`.gitignore` 已默认排除）。

## 技术栈

-   **后端**：Python · FastAPI · SQLAlchemy（sync）· SQLite（WAL）· Pydantic v2 · openpyxl · Pillow · ReportLab
-   **前端**：原生 HTML / CSS / JavaScript · ECharts（本地 vendored，离线可用）
-   **部署**：单机常驻，无外部服务依赖

## 目录结构

```
├── main.py            # FastAPI 应用与全部 API
├── database.py        # ORM 模型 + 建库 / 迁移
├── schemas.py         # Pydantic 模型
├── static/            # 前端 SPA（app.js / style.css / index.html / vendor）
│                      #  └ manifest.json + favicon.ico + icon-*.png（PWA，可加到手机主屏）
├── tools/backup_db.py # 数据库备份脚本
├── tools/smoke_test.py# 冒烟自检（隔离目录起服，不碰真实数据）
├── data/              # 运行时数据（git 忽略）
├── logs/              # 运行日志（git 忽略，10MB × 5 轮转）
└── static/uploads/    # 媒体归档（git 忽略）
```

## 媒体浏览（移动端）

| 场景 | 策略 |
| --- | --- |
| 九宫格 / 时间轴 | 图片走 `/media-thumb?f=` 320px **WebP** 缩略图；视频走 `/media-poster?f=` 服务端抽好的首帧封面（不再为一张缩略图加载整段视频） |
| 全屏看图 | `/media-mid?f=` 长边 1280px **WebP**，不直出几 MB 的原图 |
| 全屏看视频 | 先显示播放按钮，**点击才加载**（微信导出的原片可达几百 MB，避免一点开就整段缓冲）；文件本身已 `+faststart`，支持边下边播 |
| 翻页 | 预取相邻两张中等图，左右滑不白屏 |
| 退出查看器 | 自动定位回刚看的那一张（列表未展开则先展开）；页面滚动位置跨渲染保留 |

> 派生缓存目录 `uploads/.thumbs_v2/`、`.mid_v2/`、`.posters/` 均为纯缓存（点开头目录，媒体同步会跳过），可随时删除，下次访问自动重建。
> 改用 WebP 后旧的 `.thumbs/`、`.mid/`（JPEG）已失效，想腾空间可手动删除。

## 媒体优化与归档

新上传即自动处理，无需手工干预：

| 类型 | 处理 |
| --- | --- |
| 图片 | 长边压到 2000px、JPEG q85（保留 EXIF 与 ICC）；省不到 5% 就不动 |
| 视频 | 后台队列：先 `+faststart` remux（秒级，支持边下边播），分辨率超标或 >40MB 再转码 720p（H.264 CRF23 + AAC 128k），最后抽首帧封面 |

存量媒体用 `tools/media_optimize.py` 批量处理（**先归档，后压缩**，全过程可逆）：

```bash
.venv\Scripts\python.exe tools/media_optimize.py --plan        # 盘点：数量、体积、Top10、预计收益
.venv\Scripts\python.exe tools/media_optimize.py --archive     # 复制原图到归档目录并 SHA1 校验
.venv\Scripts\python.exe tools/media_optimize.py --optimize    # 就地压缩/转码（未归档的文件会跳过）
.venv\Scripts\python.exe tools/media_optimize.py --finalize    # 把「文件被占用」而没落位的转码产物补上
.venv\Scripts\python.exe tools/media_optimize.py --all         # 一条龙
```

**文件被占用时不会丢工作**：云盘同步、手机在线播放、杀毒实时扫描都可能把某个大视频锁上几十分钟，
此时 `os.replace` 会失败（甚至 `open(..., "r+b")` 直接阻塞数分钟）。工具会把转码产物存成
`<name>.mp4.part` 并登记到 `data/media_pending.json`，之后：

- 服务端每 5 分钟自动重试一次（启动日志可见「待落位重试线程已启动」），解锁即自动落位，**不重跑 ffmpeg**
- 也可以手动补：`.venv\Scripts\python.exe tools/media_optimize.py --finalize --wait 30`（最多等 30 分钟）
- `.part` 不在媒体后缀列表里，不会被相册收编；启动清理也会跳过清单内登记的文件

- 归档目录默认 `D:/Pictures/baby-archive`（用 `--dest` 改成你自己的目录），保持 `uploads/` 下的目录结构；已归档且大小一致的文件自动跳过，支持断点续跑
- 只有确认归档成功的文件才会被压缩；压缩后体积写入 `data/media_archive_manifest.json`，重复执行不重复处理
- 处理期间会在 `uploads/` 放 `.optimizing` 标记，服务端周期对账（约 120s）见到就跳过本轮，避免批量改动触发反复全量扫描
- ffmpeg 缺失时视频部分自动跳过：优先用环境变量 `FFMPEG` / PATH，回退 `imageio-ffmpeg` 自带的静态构建（已列入 requirements）

设置页「💾 媒体与存储」可按体积列出 Top 20 大文件（含所属事件夹、缩略图），便于定点清理。

## 头像（标签页 / PWA 图标）

设置页「🖼 头像与图标」上传宝宝照片 → 自动居中裁剪为正方形，生成：

- `static/avatar.png`（512）：iOS「添加到主屏」图标、`/apple-touch-icon`
- `static/avatar.ico`（16/32/48）：浏览器标签页图标（`/favicon.ico` 优先返回它）
- PWA 清单 `/static/manifest.json` 动态生成，有头像时自动换成头像

未设置时回退默认蓝底白点图标；「恢复默认图标」即删除这三个文件。

## 日志与运维

| 项目 | 说明 |
| --- | --- |
| `logs/baoji.log` | 应用日志（启动、媒体同步、异常）：单文件 10MB，保留 5 份自动轮转 |
| `logs/access.log` | HTTP 访问日志，同样 10MB × 5 轮转 |
| 日志级别 | 环境变量 `BABYWEB_LOG_LEVEL=DEBUG`（默认 INFO） |
| 启动自检 | `python tools/smoke_test.py`：在临时目录另起实例验证 API，不读写真实数据库与媒体 |
| 媒体自检 | `python tools/smoke_media_test.py`：验证上传压缩、WebP 派生图、视频转码、封面、大文件清单 |

## 列表接口分页

所有通用列表（`喂养 / 睡眠 / 尿布 / 体温 / 疫苗 / 生长`）与照片墙支持服务端分页：

```
GET /api/diapers?limit=20&offset=0      # 取前 20 条
GET /api/photos?limit=30&offset=30      # 照片墙第 2 页
```

- `limit` 省略或 `<=0` 表示不分页（保持旧行为，前端目前仍是全量拉取后本地分页）
- 单次上限 `MAX_PAGE_SIZE = 1000`
- 响应头 `X-Total-Count` 恒返回过滤后的总条数，供前端判断“还有更多”（已加入 CORS 暴露头）

## 许可证

本项目基于 [GNU General Public License v3.0](LICENSE) 开源，版权 © 2026 highwindmx。

你可以自由使用、修改和分发本项目的代码，但任何衍生作品必须以相同的 GPL-3.0 许可证发布。
Powered by WorkBuddy
