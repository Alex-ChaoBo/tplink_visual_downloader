# TP-LINK 物联云录像下载器

## v2.3.0-beta.2 补下载恢复

勾选数持续不符时，程序会重建计数进程并绕过缓存读取。红标读取超时会转到下载中心核对容量。
如果两种方式都失败，请检查下载中心后重跑原命令，保留 state 和原有录像。
完整运行时，局部识别异常连续三次且已确认队列安全后，程序继续下一台，最后补扫一次（默认开启 rescan_incomplete）。

## v2.3 进度悬浮窗

从 v2.2 更新到 v2.3.0-beta.2 时请一并复制 overlay.py、main.py、client.py、download.py、visual_mode.py。保留自己的 config.yaml 和 run.ps1，原命令不变。
run、retry 和执行补下载时默认开启，模拟运行也能预览。仅查询报告或 observe 不显示。

面板跟随前台客户端，在回放左上方显示。切换到其他窗口、最小化或空间不足时自动隐藏。
面板不接收鼠标点击。阶段计时达到 30 秒变黄、60 秒变橙，异常退出时短暂显示红色提示。
这些颜色仅提示停留时间，不会触发重试。具体错误见 state/logs。

进度条表示当前摄像头的扫描比例。队列和失败数来自程序最近一次读取，可能滞后，
面板不会额外打开下载中心。提交数包含重试提交，速度按本次运行时间计算。最终下载结果以 report 为准。

可选配置（旧配置缺省时自动使用下列值）

```yaml
overlay_enabled: true
overlay_opacity: 0.85
overlay_position: top_left
overlay_refresh_ms: 500
```

目前仅支持 top_left。若桌面布局不适合，可将 overlay_enabled 改为 false。
Windows 桌面测试可在 PowerShell 设置 $env:TPLINK_OVERLAY_TEST='1' 后运行 python -m unittest test_overlay。
另设 $env:TPLINK_OVERLAY_CLIENT='1' 可指定已打开的物联客户端作为测试窗口。

## v2.2 下载报告与补下载

在项目目录运行，未激活环境时用 `.\.venv\Scripts\python.exe` 替代 python。更新时包含新增的 report.py。查询不要求打开物联客户端。

```powershell
python main.py report
python main.py report --date 2026-12-11 --camera '盖1,盖2'
python main.py report --start-date 2026-12-06 --end-date 2026-12-11 --incomplete
python main.py report --db-only
python main.py report --csv .\report.csv
python main.py report --date 2026-12-11 --repair
python main.py report --date 2026-12-11 --repair --execute
```

- 默认读取已有数据库和同目录 reports 下每台摄像头每天最新一条有效审计记录，按录像文件名日期递归扫描下载目录两次。只统计已有任务，未运行过的日期和摄像头不会凭空列出。云端总数来自历史报告，不实时访问云端。
- 本地为非空、两次大小稳定且文件名匹配的 MP4 数量，包含可能重复的文件。已核验按登记片段一对一匹配，优先精确开始时间，允许唯一的 ±2 秒候选。未登记为云端总数减去数据库登记数。剩余为云端总数减已核验。出现未知或冲突时不计入总完成率。全部核验且最新审计明确确认完成，才显示完成。
- 查询不改数据库或录像。`--db-only` 略过磁盘检查，适合慢速共享盘。`--csv` 输出 UTF-8 BOM 文件，不覆盖同名文件。报告和 CSV 反映本次操作开始前的状态。
- `--repair` 预览未完成任务，含总数未知的历史任务。增加 `--execute` 才打开客户端操作，按实际日期与摄像头组合重新扫描，不会将所有日期和所有摄像头交叉组合。建议指定日期，可用 `--limit 20` 限制总提交数。仍遵守重试上限和歧义保护，无法确认的文件不会被替换。结束后再运行 report 核对。

## 混合版 v2.1.0-beta.1

旧配置默认启用混合模式。更新项目中的全部 Python 文件，保留原有 config.yaml、run.ps1、.venv 和 state 目录。使用原命令即可。

| visual_mode | hybrid_mode | 工作方式 |
|---|---|---|
| true | true | 混合模式，控件快速读数、视觉备用、批量 OCR |
| true | false | v2.0 的视觉优先策略，逐卡 OCR |
| false | 任意 | 旧版控件模式 |

预热后，独立进程读取已选数量或队列角标超过 100 毫秒时，会尝试匹配画面并让对应计数器在接下来的 60 秒优先使用视觉。模板未命中时继续等待读数。100 毫秒是切换阈值，不是响应上限。队列快清空时会复核红色角标是否存在。其他窗口操作仍可能受客户端响应速度影响。

同屏待识别的时长和时间戳先去重，再交给 RapidOCR 批量推理。控件状态表明未点击下载时，程序将相应批次退回待下载。点击结果不确定时保留批次对账。日志中的 Hybrid、Batch OCR、Next selection ready 和 Camera audit 可用于定位慢操作和检查遗漏。

在空闲的编辑页运行 `python benchmark_visual.py config.yaml` 对比三个模式。基准只测试计数和列表读取，不代表整日下载速度。

### 2026-12-14 本机混合模式测试

测试日期为 2026-12-11。本次新增下载 174 条，每个文件都用 ffprobe 检查了视频流、正时长和记录大小，未做完整逐帧解码。

- 盖1 已有 108 条，首轮新增 95 条。最后 14 条因失焦没有点击，原进程将其标为待确认。修复点击前取消的处理后另跑 retry 补齐 14 条。复扫用时 21.58 秒，217 条全部核验，无重复提交。
- 自动切至盖2，限制新增 65 条，分为 20、15、15、15。各批提交前活动数为 0、19、33、35。预选后三批分别耗时 8.69、4.45、4.02 秒。全部通过，摄像头阶段用时 418.22 秒。限量退出时另有 10 条已扫描未核验，599 条尚未扫描。
- 最后调整了非前台角标读取，改走独立进程并刷新队尾控件。此调整经过回归测试和只读测速，尚未再次运行长时间下载。最终构建 9528da72d748 的 77 项测试通过。
- 同一空闲窗口 5 次中位数（旧版、视觉、混合，毫秒）分别为列表 280.38 / 61.12 / 49.68，已选 0 为 1.27 / 5.41 / 1.38，队列 0 为 2.41 / 162.48 / 167.64。队列清空确认仍有额外成本。以上结果不代表虚拟机性能。

## 视觉版 v2.0.0-beta.1

此分支默认启用视觉模式，沿用现有命令和数据库。更新时请复制全部 Python 模块，包含新增的 `visual_mode.py`，保留本机配置、脚本、虚拟环境和状态文件。不需要额外安装依赖。设置 `visual_mode: false` 可以切回旧版操作方式。完整回退点是 `codex/v1.5-baseline`。

首次进入编辑页时通过 UI Automation 确定窗口内各区域，使用 Win32 局部截图和 OpenCV 识别。正常选片按单卡分组点击，跳过整小时快捷选择。数字模板存储在调试目录的 visual-v2.sqlite3，两个稳定样本一致后才复用，冲突模板作废。时间戳数字样本保存在 ocr-v2.sqlite3。角标消失时仍须核对控件，不能凭一张无红色的截图假定队列已空。

启动、日期和摄像头切换、首次按钮校验、异常恢复和最终对账仍依赖控件。只有校准后的数字查询受单独读数进程保护，首次启动等候上限 12 秒，后续 4 秒。中心加载动画持续 15 秒会触发重建选择。保持窗口在前台、桌面解锁，运行中不要手动改变窗口或操作下载中心。

### 本机测试

在空闲的云录像编辑页运行 `python benchmark_visual.py config.yaml`，将窗口置于前台，比较同一窗口下两种方式的读数，预热 3 轮后交替测量 5 轮，输出中位毫秒数。测试不点击下载。若读数变化会终止。回归测试使用 `python -m unittest discover`。

2026-12-14 本机 2560×1392 窗口、96 DPI。列表截图和滚动位置读取从 283.79 ms 降至 39.04 ms。已选 0 和空队列分别从 1.09 和 2.41 ms 增至 5.20 和 155.72 ms。列表测试不包含 OCR。未验证虚拟机和全天吞吐率。

本机 12 月 11 日「盖1」限量测试，第一轮 20+1 全部核验，发现空队列读数滞后。修复重读角标和从列表中段回顶的问题后，第二轮 20+15 全部核验（build 688cc76a1984），相机任务用时 145.61 秒。首批提交确认后 0.175 秒开始下一批，预选耗时 16.88 秒，第二次提交时仍有 14 条活动任务。两轮 56 个不同文件均经 ffprobe 检查视频流、正时长并核对文件大小。限量任务未覆盖全天。

## 核对版本

在项目目录运行 `python main.py --version`，无需登录客户端或读取配置。正常运行时，终端和下载日志开头也会显示版本号和 build。可在 Z 盘源目录和 C 盘运行目录分别执行命令，核对两边输出是否一致。

发布时更新 main.py 的 VERSION。build 根据 RUNTIME_FILES 中的 Python 源码自动计算，忽略换行格式差异，不包含配置、运行脚本、依赖和数据库。新增运行模块时应同步更新文件列表。此命令仅检查本地版本，不联网查询 GitHub。

## 本机下载程序

在已登录的本机 Windows 桌面运行。先打开录像回放的「云录像」页，再点「编辑」进入可见复选框的状态。保持窗口可见、桌面解锁，运行期间不要同时操作客户端。日期采用客户端本地日期。

```powershell
cd tplink_visual_downloader
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item config.example.yaml config.yaml
# 将 config.yaml 的 download_root 改成客户端实际导出目录
.\.venv\Scripts\python.exe main.py observe
.\.venv\Scripts\python.exe main.py run --date 2026-12-09 --camera "12.7CD-13" --dry-run
.\.venv\Scripts\python.exe main.py status
```

`observe` 保存去除手机号、输入框文本的控件树至 `debug/controls.tsv`，并将卡片标注截图写到 `debug/screenshots/`。双击 `observe.cmd` 可以在已登录的交互桌面运行只观察测试，输出见 `debug/observe.log`。默认 dry-run 会改变日期和摄像头以及滚动列表，不勾选和下载。 `--execute` 才提交下载。单段验证可加 `--limit 1`，后面依次改为 5、50、51，避免在校准完成前下载整天录像。

```powershell
.\.venv\Scripts\python.exe main.py run --date 2026-12-09 --camera "12.7CD-13" --limit 1 --execute
.\.venv\Scripts\python.exe main.py run --start-date 2026-12-08 --end-date 2026-12-09 --camera all --execute
.\.venv\Scripts\python.exe main.py run --start-date 2026-12-08 --end-date 2026-12-09 --camera '盖1,盖2,12.7CD-13' --execute
.\.venv\Scripts\python.exe main.py retry --date 2026-12-09 --camera "12.7CD-13" --execute
.\.venv\Scripts\python.exe -B -m unittest discover
```

逗号分隔的摄像头名称会按输入顺序执行并去重。未知摄像头会在提交下载前报错。

v1.5.0 默认首批最多 20 条（initial_batch_size），确认提交后直接预选下一批，默认 15 条（continuous_batch_size）。旧配置不用改。当前屏时间戳和剩余勾选框校验通过就复用位置，日志显示 Cursor reused。预选完成再读取角标，Badge read 记录读取耗时。活动任务、已知失败占位和待提交数合计不得超过 50。容量不足时保留选择并等空位，读不到角标时回退到下载中心。恢复旧批次时按可用空位调整。

默认 retry_limit 为 3，包含首次提交。队列空闲且失败列表全部可见、数量相等、文件名前缀逐条匹配、每条均有剩余次数且没有对应文件时，才会点“全部重试”。重试次数先写入数据库。存在无关失败、已耗尽次数的项目或读不清的行时不点。失败列表非空时，已记为失败的片段暂不另占新槽，包括 retry 命令。可在脚本退出后查看客户端失败项，待客户端重试成功或失败队列为空后重新运行。即使带 --limit，发现失败或待确认记录也会返回非零退出码。

零散卡片每组最多点击 8 条，每次点击后等待 120 毫秒。每组核对总数和卡片状态，只有确认漏选的卡片才会补点一次。

设 `adaptive_refill: false` 恢复固定补队列模式，此时用 `refill_size` 指定补入数量。旧配置未指定 adaptive_refill 时，refill_size 为 5–49 默认动态，为 1–4 保留小批固定模式。设为 0 保留预选并等待前一批对账完成。设 `overlap_selection: false` 恢复串行。`--limit` 仍限制整个任务提交总数。

下载程序使用独立的 `state/downloads.sqlite3` 和累计日志 `state/run.log`。每次 `run` 和 `retry`（包括试运行）还会在数据库旁的 `logs` 目录生成一个独立的 UTF-8 日志，默认位置是 `state/logs/`。启动时终端会打印本次日志的完整路径，排查问题时可以直接发送该文件。

### 续跑与异常处理

用 Ctrl+C 中断后，重新运行同一条命令。原有 SQLite 数据库会自动增加 checkpoints 表，无需替换。保留 config.yaml、数据库及录像。下载中心通过单击回放时间文字或工具栏空白处关闭，并确认面板消失。程序不会清空下载队列。

执行下载时，程序在空闲的编辑页短暂全选以读取客户端总数，随后取消并确认已选为零。它检查已扫描前缀的文件、大小和归属，再按滚动条百分比定位。只有云端总数和可见时间锚点也能核对时，才会快速续跑。缺文件、锚点变化或没有可靠断点时从顶部扫描。retry 始终从顶部排查失败片段。相同总数并不能排除云端替换了等量片段。

OCR 先查内存和 debug/ocr-v2.sqlite3 中的图像摘要缓存，再尝试用高置信度样本学习的数字模板，无法确定时回退到 RapidOCR。识别不确定时重新截图，必要时小幅回滚并检查两屏重叠。可恢复的页面错误最多尝试三轮。确认队列空闲后，仍无法识别的摄像头会记录未完成并继续下一台。提交结果不明、下载中心不可读等情况会停机保留现场。

v1.2.0 默认在每台摄像头开始时建立文件索引，连续补队列时复用索引，收尾和异常恢复时重新扫描。下载中心提供初始失败数，后续直接读取工具栏红色角标，1 秒内复用读数，提交后立即失效。角标无法确认、活动数量持续 60 秒未变、队列超限或最终对账时重新读取下载中心。历史录像可能落在实际下载日期的目录，数据库保存相对路径。匹配顺序为同名摄像头、同一录像日期、精确开始时间优先，其次为双向唯一的 ±2 秒候选。支持 _0(1).mp4 等副本名。多个候选或归属不清会标为 review。队列归零且连续两次大小稳定、非空后再确认。ffprobe 可独立抽检。存储读失败会退避重试，storage_retry_seconds 默认 45 秒，超时保留任务。Windows 自身阻塞的网络调用可能花费更长时间。

### 对账报告

每次运行在数据库旁的 reports 目录写入一个 JSONL 文件，每个日期和摄像头一行。cloud_total 为客户端全选计数，scanned 为看到的唯一片段数，submitted 为本次新提交数，verified 包含已核对的历史文件。failed、review、missing、unscanned 分别表示失败、待确认、已扫描但未确认、尚未扫描。unresolved 列出已扫描的未完成时间和状态。rate 是已核对数占客户端总数的比例，elapsed_s 为用时秒数。

只有确实到底且客户端总数、扫描数和通过数相等，complete 才为 true。没有可靠总数时为 null，限量下载、试运行和中途停止不能据此推断整天完成。完整 run --execute 有遗留问题时会在处理其他安全可继续的摄像头后返回非零退出码。查看最近一次报告可运行

```powershell
Get-ChildItem .\state\reports\*.jsonl | Sort-Object LastWriteTime -Descending | Select-Object -First 1 | Get-Content -Encoding UTF8 | ForEach-Object { ConvertFrom-Json $_ } | Format-Table date,camera,cloud_total,verified,failed,review,missing,unscanned,complete
```

当前实际环境为 Windows 客户端 4.11.11.1619、Python 3.9.21、ffprobe 6.1.1。初次只观察时的窗口截图为 1788×1056，DPI 96（100%），云录像树区域为 1699×478。程序按当前窗口矩形定位。不同客户端缩放或主题先重跑 `observe`。OpenCV 只在录像列表裁剪区域工作，缩略图截图保存在本地。

第二阶段的补充捕获使用已安装的 TShark 进行一次 3 秒、仅 TCP 443 的尝试。NPF 驱动未运行，可见的回环接口无法打开，捕获 0 个包。GUI 是第二阶段的实现路径。

## 第一阶段调查结论

目标是从国内 TP-LINK 物联的已授权账号，按摄像头和日期下载现存的云录像。已跑通 Windows 客户端的一段真实下载。纯 API 下载尚未打通，完整自动下载程序仍待实现。

| 路径 | 证据及结论 |
| --- | --- |
| 国内物联云存储 | 厂商文档给出客户端每批最多 50 段。文档称共享副账号只能回放，而当前账号的实测可下载。账号的具体角色未从客户端后台确认。公开资料未确定设备枚举、录像分页、下载地址、服务端并发或续传接口。 [云存储说明](https://security.tp-link.com.cn/service/detail_article_4888.html) |
| Windows 设备 SDK 2.0.5.0 | 本机 SDK Demo 先用设备地址调用 `SDKInitDevice`，再用设备密码调用 `SDKReqLogin`。录像查询和下载函数基于该设备会话，未找到物联账号登录或该账号的云录像枚举入口。 [设备 SDK](https://open.tp-link.com.cn/sdk/m?platform=%E8%AE%BE%E5%A4%87%E8%83%BD%E5%8A%9B%E5%BC%80%E6%94%BE) |
| 商用云 / VMS | 商用云有企业开放鉴权和回放 URL，VMS 有按天搜索和导出 MP4。公开资料未证明这些接口能读现存的普通物联云存储。 [商用云](https://open.tp-link.com.cn/tums/?item=-6) · [VMS 搜索](https://open.tp-link.com.cn/private/V2.0.19/4.4.5) · [VMS 转 MP4](https://open.tp-link.com.cn/private/V2.0.19/4.7.2) |
| dimme/tapo-cli | 源码使用海外 Tapo 区域网关、Tapo Care 域名、移动端请求签名及会话令牌。使用 requests、Click 和 PyCryptodome。按其源码，部分请求关闭 TLS 校验，签名材料硬编码，且代码未标注许可证。仅做源码检查。 [源码](https://github.com/dimme/tapo-cli/blob/main/tapo-cli.py) · [依赖](https://github.com/dimme/tapo-cli/blob/main/requirements.txt) |
| kandotrun/tapo-care-backup | API 源码有 Tapo Care 设备/片段请求、分页和下载逻辑，依赖 requests 和 PyCryptodome，能处理服务返回解密密钥的 TS 文件。未找到国内物联适配。仅做源码检查。 [API 源码](https://github.com/kandotrun/tapo-care-backup/blob/main/src/tapo_care_backup/api.py) · [依赖](https://github.com/kandotrun/tapo-care-backup/blob/main/pyproject.toml) |
| pytapo | 文档中的录像下载用摄像头 IP 访问 SD 卡录像。 [下载说明](https://pypi.org/project/pytapo/#downloading-recordings) |

## 实验记录

| 实验 | 实际结果 |
| --- | --- |
| A 获取设备 | Windows 无障碍树读到 8 台摄像头。API 未验证。 |
| B 指定日期录像 | 读取当前日期字段、云录像树、小时勾选项和选中计数。视频卡片在无障碍树中没有可用名称，单片复选框通过截图定位。没有遍历整天。API 未验证。 |
| C 获取下载地址 | 现有客户端日志未提供匹配本次试下载的授权请求或下载 URL。TShark 在当前执行环境仅列出回环和 ETW。没有取得可复用的物联云录像 HTTPS 请求响应。API 未验证。 |
| D 真实下载 | 通过控制已登录客户端，将 2026-12-09 00:00:51 的一段录像加入下载。下载中心的成功列表出现该录像。找到导出的 MP4，6,019,770 字节，ffprobe 读到 H.264、50.55075 秒、719 帧，无解码报错。此实验走客户端界面。 |
| E 分页与并发 | 未执行多段下载，服务端分页、并发与续传未验证。 |

GUI 实测还确认下载中心可以读出正在下载、下载失败和下载成功三类计数，结果按时间追加。文件落在 `D:\TP-Link\cloud\YYYYMMDD`，试下载文件名含摄像头名及片段开始、结束时间。客户端的下载历史数据库以 SQLite 只读打开时报 `file is not a database`，目前可从成功列表和导出文件双重核对。

## 已交付的录像检查命令

使用 Python 3.9+ 和 PATH 上的 ffprobe。该命令逐帧读取视频并检查时长和错误输出，原文件保持原样。

```powershell
python -B verify.py "D:\TP-Link\cloud\20261209\12.7CD-13_20261209000051-20261209000142_0.mp4"
python -B -m unittest discover
```

## 第一阶段记录的接入条件

纯 API 路线需要厂商确认现有物联云录像的授权 API，或从当前客户端正常操作中取得可复用的授权请求。当前证据只支持客户端路径。若采用客户端自动化，日期、设备、小时选择、下载按钮及计数可用稳定 UIA 控件定位，卡片筛选需要视觉识别。每次下载前需要核对选中条数，成功还需要匹配导出文件并完成视频核验。SQLite 应由下载程序单独维护，以摄像头和片段起止时间为键，结合现有文件恢复到片段级。无人值守需要可交互的 Windows 桌面。

部署在 Ubuntu 所在机房的 Windows 虚拟机能让录像走服务器侧网络。建议客户端下载到虚拟机本地目录，核验后交给同机房的 Ubuntu 存储。Ubuntu 直接下载取决于可用 API。继续用个人电脑下载或直接向异地映射盘写入，录像仍会经过个人网络。

## v1.4.0 识别异常与补扫

原有命令不变。正常全量 `run --execute` 结束后，程序会对有遗漏或待确认的摄像头再从头扫描一次，逐条勾选，跳过已对账的文件。可在 config.yaml 中设置 `rescan_incomplete: false` 关闭补扫。指定 --limit、预演或 retry 时不追加补扫。

读不到部分未勾选卡片时，程序保留调试截图，禁用该屏的整小时勾选，继续处理能确认的录像。已选卡片身份不清时先重建选择。整屏无法识别、队列不明、文件归属不唯一时不会盲目提交。最终仍有遗漏会报告 Incomplete camera(s)。同一日期和摄像头在报告中可能有多行，以最后一行为准，不要累加。

