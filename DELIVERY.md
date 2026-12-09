# 交付说明：温度记录仪参数配包工具（Flask 离线页）

交付时间：2026-12-08　交付目录：`/workspace`（git 仓库 `main`，初始提交之外新增本应用全部文件）

## 一、做了什么

从零实现了一个纯离线 Flask 配包页，覆盖“上传两份 Intel HEX → 绝对地址比对 → 擦页判定 → 校验拦截 →
清单生成 → 模拟擦写回读 → 下载配包 HEX”的完整闭环，并提供 Docker Compose 启动与 5 组样例
（题目要求的跨 64 KiB、尾部截断、待擦页缺口各一组，另加校验和、地址重叠两组错误样例）。

新增/编写的文件：

| 文件 | 作用 |
|---|---|
| `app/hexintel.py` | Intel HEX 逐行解析（仅 00/01/04）、校验和/重叠/截断/类型校验，错误带文件名+行号；HEX 生成器（32 B/记录、跨 64 KiB 自动插 04、重算校验和、EOF） |
| `app/planner.py` | 绝对地址比对；补丁缺原值逐地址报错；256 B 页分组；`new & ~old ≠ 0` 的 0→1 位判定擦页；待擦页完整性与首个缺口；擦页写回整页镜像、免擦页只写改动字节；模拟擦写回读 |
| `app/server.py` | Flask 路由：`GET /`、`POST /analyze`（同时挂 `/`）、`/demo/<key>`、`/samples/<f>`、`/download/<token>`、`/api/analyze`、`/api/demo/<key>`、`/healthz`；进程内下载令牌注册表；兼容多种上传字段名 |
| `app/templates/index.html`、`app/static/app.css` | 中文页面：上传表单、错误清单（文件/行号/地址标签）、三张统计卡（擦除页地址、写入字节数、HEX 文件大小）、逐页清单表、改动明细表、模拟回读结果、下载按钮、样例区、规则说明；无任何外部资源 |
| `samples/*.hex`（10 个）+ `samples/README.md` | 5 组确定性样例及预期说明 |
| `scripts/make_samples.py` | 仅用标准库重新生成全部样例 |
| `scripts/verify_delivery.py` | 交付前 30 项自检（规则断言 + Flask test client HTTP 全链路 + 对下载 HEX 重新解析并独立执行擦/写/回读） |
| `tests/`（3 个文件，26 用例）+ `pytest.ini` | 解析器、规划器、HTTP 端到端测试 |
| `Dockerfile`、`docker-compose.yml`、`requirements.txt`、`.dockerignore`、`.gitignore`、`README.md` | 容器化与使用文档 |

## 二、需求对照检查

| # | 需求 | 实现位置 | 验证方式与结果 |
|---|---|---|---|
| 1 | Flask 离线配包页，上传读回档+补丁，HEX 只含 00/01/04 | `app/server.py`、`app/hexintel.py:parse_hex_text`（`ALLOWED_TYPES`，其他类型报 `record-type` 带行号） | pytest `test_unsupported_record_type_rejected_with_line`；页面与 CSS 均本地，无 CDN |
| 2 | 按绝对地址比对；补丁地址缺原值报出该地址 | `planner.plan_update` 第 1 步；错误 kind=`missing-original`，含 `address` 与补丁行号 | `test_missing_patch_original_reports_address`；verify 第 5 节 JSON 断言 |
| 3 | 每页 256 B；有 0→1 位才擦整页；擦后 FF | `PAGE_SIZE=256`；`up_mask = new & (~old) & 0xFF`，非 0 即 `needs_erase`；模拟中整页置 `0xFF` | `test_bit_direction_erase_vs_inplace`、`test_erase_then_full_rewrite_preserves_neighbor_bytes` |
| 4 | 待擦页须完整读回，缺字节报首个缺口 | 擦页前扫描 `range(page,page+256)`，`missing[0]` 即最小缺口 | gap 样例：报 `gap_readback.hex` 待擦页 `0x0000` 缺 64 B、首个缺口 **`0x0040`**；`test_gap_sample_reports_first_gap_address` |
| 5 | 擦写后参数=新值、其余保留原值；免擦页只写改动字节 | 擦页写完整 256 B 目标镜像（补丁取新值、其余取 `rb`）；免擦页 `write_map` 仅变化字节 | cross64 独立回读 1024 地址 0 不一致；7 个参数点全部为新值；其余 1017 字节全部等于原值 |
| 6 | 校验和错误/地址重叠/截断标明文件和行号 | `hexintel.Issue(filename,line,kind)`；页面标签与 JSON `errors[].file/line` | checksum 样例→`checksum_patch.hex 第 2 行`（正确 0xBB/实际 0x00）；overlap→`overlap_readback.hex 第 2 行`（与第 1 行重叠）；truncated→`truncated_patch.hex 第 3 行` 截断+缺 EOF |
| 7 | 有错就不给下载 | 任一 parse/语义 issue → 不生成 token、页面无 `/download/` 链接；`/api/analyze` 返回 422 | 4 个错误样例上传后页面均无下载令牌（verify 逐项正则断言）；未知 token 返回 404 |
| 8 | 网页列出擦除页地址、写入数据字节数、下载 HEX 大小 | 结果页三张统计卡 + 擦除页芯片 + 下载按钮文案 | 真实 curl 页面含 `0x0000/0xFF00/0x10000`、`770 字节`、`1868 字节`；下载响应 `Content-Length: 1868`、`X-HEX-Size: 1868` |
| 9 | Docker Compose 启动 | `Dockerfile`（python:3.12-slim + gunicorn，`app.server:app`，含 HEALTHCHECK）、`docker-compose.yml`（`8000:8000`） | 用与 Docker CMD 完全相同的 `python3 -m gunicorn -w 1 --threads 4 -b 0.0.0.0:8000 app.server:app` 本机启动并 curl 通过（见下“实测”）；**本沙箱无 docker 运行时，未实际构建镜像**（见未完成项） |
| 10 | 附跨 64 KiB、尾部截断、待擦页缺口样例 | `samples/cross64_*`、`truncated_*`、`gap_*`，页面样例卡片与 `/demo/<key>` | 三组场景全部实测符合预期（见下） |
| 11 | 交付前对照需求检查、模拟擦写回读、说明结果与未完成项 | `scripts/verify_delivery.py` + 本文件 | 30/30 通过；pytest 26/26 通过 |

## 三、实测结果（本环境真实执行）

环境：Linux 容器（Python 3.11.2），用户级安装 Flask 3.0.3、pytest 8.3.3、gunicorn 23.0.0；
沙箱内**没有 docker / docker compose 命令，也没有 `/var/run/docker.sock`**。

1. 单元/集成测试：`python3 -m pytest tests/` → **26 passed**（解析 9、规划 7、HTTP 10）。
2. 交付自检：`python3 scripts/verify_delivery.py` → 退出码 0，**合计 30 项检查通过 30、失败 0**。
3. 真实 WSGI 服务：以 Dockerfile 同款 gunicorn 命令（`python3 -m gunicorn -w 1 --threads 4 -b 0.0.0.0:8000 app.server:app`）
   在 `0.0.0.0:8000` 临时启动并完成下列 curl 实测，核验结束后已停止该进程、清理缓存：
   - `GET /healthz` → `{"status":"ok"}`；`GET /` → 200；`/static/app.css` → 200（12032 B）。
   - 标准字段上传 cross64：`POST /analyze` → 200，页面显示擦除页芯片
     `0x0000`（十进制 0）、`0xFF00`（65280）、`0x10000`（65536），
     写入 **770** 字节，HEX 文件 **1868** 字节（27 行）。
   - `GET /download/<token>` → 200，`Content-Type: application/octet-stream`、
     `Content-Disposition: attachment; filename="temperature_recorder_config.hex"`、
     `Content-Length: 1868`、`X-HEX-Size: 1868`。
   - 把**实际 curl 下载到的** `/tmp/downloaded.hex` 重新用本工具解析（合法、770 数据字节、EOF 在第 27 行），
     独立执行“擦 3 页→写 HEX→回读”，对 1024 个读回地址比对：**mismatches = []**；
     7 个参数点回读值 `0x0010=0x34、0x0100=0xC0、0x0101=0x07、0xFFF4=0x01、0xFFF6=0x81、0x10008=0x55、0x10009=0x7F` 全部正确。
   - 错误场景真实上传：truncated 页含 `truncated_patch.hex`、`第 3 行`、截断描述且页面 `/download/` 计数为 0；
     `/demo/gap` 含“首个缺口地址为 0x0040”；checksum/overlap 分别定位第 2 行；
     `POST /api/analyze` gap 返回 **422** 且 JSON `errors[0].address=64`。
   - 字段兼容性：别名 `readback_file/patch_file` 上传 gap 正常拦截；两个同名字段 `file` 上传 checksum 走顺序回退也正确定位第 2 行。
4. 样例关键数字（cross64）：擦页 3×256=768 B 整页写回 + 免擦页 2 B 改动 = **770 数据字节**；
   生成 HEX 25 条数据记录 + 1 条 `04`（upper=1，跨段时插入）+ 1 条 EOF = 27 行、**1868 字节**。

核验脚本输出摘要（`/tmp/final_verify.txt`）：

```
[PASS] cross64 擦除页恰为 0x0000/0xFF00/0x10000（跨 64KiB）
[PASS] cross64 写入字节数=770（3×256+2）
[PASS] cross64 HEX 文件大小=实际字节数=1868
[PASS] cross64 独立模拟擦写回读全部一致（1024 地址）
[PASS] cross64 七个参数点回读为新值 / 其余 1017 个读回字节全部保留原值
[PASS] truncated 检出截断且标明文件+第3行
[PASS] gap 报首个缺口 0x0040 且不出包
[PASS] checksum 标明 checksum_patch.hex 第 2 行
[PASS] overlap 标明 overlap_readback.hex 第 2 行
... HTTP 全链路 16 项 ...
合计 30 项检查，通过 30，失败 0
```

## 四、启动方式（交付后）

```bash
# 容器（题目要求方式）
docker compose up --build        # http://localhost:8000

# 或本机
python3 -m pip install -r requirements.txt
python3 -m app.server           # http://localhost:8000

# 自检
python3 -m pytest tests/
python3 scripts/verify_delivery.py
```

页面底部“内置样例”卡片可直接运行 5 个场景；三个必需样例也可在 `samples/` 中找到原始 HEX 自行上传。

## 五、未完成项与限制（如实说明）

1. **未在本沙箱实际执行 `docker compose up --build`**：环境内没有 docker CLI/daemon（`docker: command not found`，
   无 `/var/run/docker.sock`，且无 sudo/apt 权限安装）。已用与镜像启动命令逐字一致的 gunicorn 命令完成本机实测，
   并通过 Flask test client 覆盖全部路由；Dockerfile 仅依赖官方 `python:3.12-slim` 与 PyPI 上固定版本的
   Flask/gunicorn，在具备 Docker 与网络（或基础镜像/包缓存）的交付环境中可直接构建。
2. 未对接真实温度记录仪硬件/编程器；题目要求的“擦写并回读”以服务端确定性模拟完成，
   模拟严格按清单执行（擦页置 FF → 写入生成 HEX 的数据字节 → 逐地址比对），且核验脚本用独立于规划器的代码路径复算。
3. 下载令牌存于单进程内存（TTL 1 小时、上限 32 个），因此 Compose 刻意使用 `gunicorn -w 1`；
   若将来多副本部署，需把令牌/配包改为共享存储或改用签名令牌。当前离线单机维修场景不受影响。
4. 未做浏览器像素级截图校验（环境无浏览器）；页面为纯 HTML+本地 CSS、无 JS 依赖，
   已通过 HTTP 200/内容断言与 Jinja 渲染（含成功、四类错误、demo、404 各分支）验证。
5. 按常规交付约定，未执行 git commit（用户未要求）；全部改动均在工作区，可自行审阅后提交。

---

# 六、新增需求交付：读回档恢复入口（2026-12-09）

## 6.1 需求与实现对照

任务：温度记录仪两次读回的闪存档都不完整时，给网页加「读回档恢复」入口；上传同一台记录仪
同一刷写状态的两份 Intel HEX 后可反复选择页范围、无需重传；输入沿用 00/01/04；只采用校验通过且
地址可确认的数据；尾部截断不影响前面已确认数据；损坏 04 或类型不明坏行使高地址失去依据，该行到
下一条有效 04 之间数据不采用；下载 HEX 只收录所选范围内 256 B 齐全且同址无冲突的页且回读一致；
待补读页各标第一个缺失或冲突绝对地址；原配包入口仍只接收整档校验通过的输入；Docker Compose 可启动。

| # | 需求 | 实现位置 | 验证 |
|---|---|---|---|
| R1 | 网页新增恢复入口，主页可达 | `templates/index.html` 顶部导航链接 + 入口横幅（`/recovery`）；`app/templates/recovery.html` 新工作台；`app/static/app.css` 新增样式 | pytest `test_recovery_page_and_home_entry`；curl `GET /` 含 `/recovery` |
| R2 | 上传两份同机同状态 HEX，上传一次反复选范围不重传 | `server._RECOVERY_SESSIONS`（sid 注册表，1h TTL/32 个）；`POST /recovery/upload` 建会话；`GET /recovery/s/<sid>?start=&end=` 与 `POST /recovery/range/<sid>` 反复渲染；范围表单为无 JS GET | `test_recovery_upload_then_repeated_range_switches_without_reupload`；verify 第三部分同会话高/全范围切换 |
| R3 | 输入沿用 00/01/04 | `recovery.ALLOWED_RECOVERY_TYPES`；其余类型（含 02/03/05）按类型不明坏行处理 | `test_unknown_type_02_line_invalidates_basis` 等 |
| R4 | 只采用校验通过且地址可确认的数据记录 | `recovery.parse_recovery_text`：结构完整 + 校验和通过 + `basis_valid` 才把 00 字节入证据 | `test_bad_checksum_data_line_skipped_without_losing_basis`；样例 A 第 18 行坏校验记录被跳过 |
| R5 | 尾部截断不影响前面已确认数据 | 截断行仅本行丢弃，追加 `eof-missing` info 诊断；此前观测全部保留 | `test_tail_truncation_keeps_all_previous_confirmed_data`；样例 A 第 57 行截断而前 56 行 1504 字节全采纳 |
| R6 | 损坏 04 / 不明坏行 → 高地址失据，到下一条有效 04 间数据不采用 | `BasisGap(start_line, end_line)` + `basis_valid` 状态机；坏 04（校验错/长度非 2/截断/过长）、无冒号/非 hex/短于 8 字符/未知类型均触发；有效 04 恢复；无后续 04 则延续到 EOF | 4 个解析器单测精确断言行区间 `(28,33)`、`(47,52)`、`(1,3)`、`(2,None)` |
| R7 | 下载 HEX 只收所选范围内 256 B 齐全且同址无冲突页 | `recovery.analyze_range` 双档证据合并 + 页级判定；`backup_map` 仅含 backup 页 256 共识字节；`build_hex_text` 生成 | 样例全跨度恰 5 页/1280 字节/3068 B；`test_recovery_download_..._roundtrips` |
| R8 | 回读时地址和值一致 | `recovery.verify_recovery_hex` 用严格解析器回解析生成 HEX 并逐地址比对 + 越界检查；HTTP 下载实测 | verify「生成 HEX 重新解析…一致」「实际 HTTP 下载…一致」；gunicorn + curl 下载 3068 B 回解析 1280 字节 0 issue |
| R9 | 待补读页各标第一个缺失/冲突绝对地址 | `PageReport.first_problem_address`（缺失/冲突地址取最小）+ `first_problem_message`（含两档文件名、行号、值）；HTML 补读清单表 + JSON `reread_pages[].first_problem_hex/kind` | 样例：`0x0100→conflict 0x0110`、`0x0500→missing 0x0540`、`0x10100→conflict 0x10190`（跨 64KiB） |
| R10 | 原配包入口仅接收整档校验通过输入 | 未改动 `hexintel.parse_hex_text` 严格路径；`/analyze`、`/api/analyze` 行为不变；含坏行的恢复样例上传原配包接口仍 422 | `test_strict_package_entry_still_requires_whole_file_validation`；原 26 测试 + verify 前 30 项全绿 |
| R11 | Docker Compose 启动 | 复用同一 `Dockerfile`（COPY app/samples 整目录，新文件自动入镜）与 `docker-compose.yml`（8000:8000、单 worker 与内存注册表匹配）；新增路由无新依赖 | 用 Dockerfile 同款 gunicorn 命令（`-w 1 --threads 4 -b 0.0.0.0:8000 app.server:app`，本次实测绑 127.0.0.1:8010）curl 全链路通过；**沙箱仍无 docker CLI/daemon，未实际构建镜像**（同前五节限制） |
| R12 | 自动化接口与可测试性 | `POST /api/recovery/upload`（别名 `/api/recovery/analyze`）、`POST|GET /api/recovery/range`、`GET /api/recovery/session/<sid>`、`GET /api/recovery/demo/<key>`；HTML 路由 `/recovery`、`POST /recovery/upload`（别名 `/recovery/analyze`）、`GET /recovery/s/<sid>`、`POST /recovery/range/<sid>`、`GET /recovery/download/<sid>`、`GET /recovery/demo/<key>`（`/readback`、`/recover` 为 `/recovery` 跳转别名；上传时可带 start/end 初范围） | 23 个新 pytest 用例 + verify 新增 30 项全通过 |

## 6.2 新增/修改文件

| 文件 | 说明 |
|---|---|
| `app/recovery.py`（新增，约 470 行） | 容错恢复解析器（逐行取证、04 盲区状态机、诊断/BasisGap 数据类）、页范围解析与上限、证据合并、256 B 页判定、首问题定位、备份 HEX 生成与回读核对、页簇建议 |
| `app/templates/recovery.html`（新增） | 恢复页：流程说明、会话与两档逐行诊断（可展开）、页范围 GET 表单与快捷页簇、统计卡、回读核对条、下载盒、补读清单表、可备份页表、全部页明细、上传表单、恢复样例卡、规则 |
| `app/server.py`（修改） | 恢复会话注册表与选择器；11 个恢复路由（HTML + JSON + demo + 下载）；样例白名单纳入 `recovery_*`；新增 `Response/redirect` 导入；配包路由零改动 |
| `app/templates/index.html`（修改） | 顶部 `.topnav` 增加「📚 读回档恢复入口 →」；流程前增加入口横幅（说明 + CTA）；运行方式增加 `/recovery` 说明 |
| `app/static/app.css`（修改） | 新增 topnav/入口横幅、恢复文件卡/诊断列表/盲区标签、范围表单与快捷按钮、恢复统计卡与徽章、补读/备份行、明细折叠、响应式规则 |
| `scripts/make_samples.py`（修改） | 新增 `build_recovery()` 与辅助函数，生成 `samples/recovery_a_readback.hex`（56 换行/57 行）与 `recovery_b_readback.hex`（57 行）；重新生成既有 10 个样例与 HEAD 版本逐字节一致（确定性未破坏） |
| `samples/recovery_a_readback.hex`、`samples/recovery_b_readback.hex`（新增） | 综合恢复样例：坏校验 00 行（A:18）、损坏 04 盲区（A:28→33）、尾部截断（A:57）、不明类型 02 盲区（B:47→52）、两处冲突（0x0110、0x10190）、一处缺口（0x0540） |
| `samples/README.md`（修改） | 新增恢复样例场景表、坏行/取证区间表与预期数字 |
| `tests/test_recovery.py`（新增，23 用例） | 解析规则 8、合并/判定/范围 5、HTTP 全链路（含别名与上传时范围）10 |
| `scripts/verify_delivery.py`（修改） | 新增第三部分 30 项恢复自检；总计 **60/60 通过** |
| `README.md`（修改） | 双入口说明、`/recovery` 使用流程与规则表、完整路由表、目录结构、测试计数（pytest 48 / verify 60） |

## 6.3 实测结果（本环境真实执行，2026-12-09）

环境：Python 3.11.2（系统无 pip，已用 get-pip 装用户级 pip 并安装 `Flask==3.0.3`、`gunicorn==23.0.0`、`pytest`）；
沙箱无 docker。

1. `python3 -m pytest tests/` → **49 passed**（原 26 全部保持通过 + 新增 23）。
2. `python3 scripts/verify_delivery.py` → 退出码 0，**合计 60 项检查通过 60、失败 0**（原 30 项配包检查 + 新 30 项恢复检查）。
3. 以 Dockerfile 同款 gunicorn 命令在 `127.0.0.1:8010` 启动并 curl 实测（核验后已停止）：
   - `GET /healthz` → `{"status":"ok"}`；`GET /recovery` → 200；`GET /static/app.css` → 200（18304 B）；`GET /` → 200。
   - `POST /recovery/upload`（curl `-F` 上传两份 recovery 样例）→ 200，工作台 30615 B，含会话 sid 与低簇判定。
   - `GET /recovery/s/<sid>?start=0x0000&end=0x10100` → 200（383504 B，含 258 页明细），页面含 `0x0110/0x0540/0x10190`、可备份/需补读清单与下载名。
   - `GET /recovery/download/<sid>?start=0x0000&end=0x10100` → 200，**3068 B**，
     `Content-Disposition: attachment; filename="readback_recovery_backup.hex"`、
     `X-HEX-Size: 3068`、`X-RECOVERY-BACKUP-PAGES: 5`；把实际下载字节重新解析 → 合法、**1280 数据字节、0 issue**，
     与引擎合并镜像逐地址一致。
   - 同服务回归原配包：`POST /analyze` cross64 → 成功页含 `770/1868/配包生成成功` 与令牌；`GET /download/<token>` → 200/1868 B；
     `GET /recovery/demo/recovery` → 302 到 `/recovery/s/<sid>?start=0x0000&end=0x0500`。
4. 样例关键数字（恢复综合样例）：
   - A 档采纳 47 条记录 / 1504 字节；B 档采纳 48 条记录 / 1536 字节；
   - 低簇 `0x0000–0x0500`：备份 4 页（1024 B HEX，文件 2444 B），补读 2 页（`0x0100` 冲突首址 `0x0110`、`0x0500` 缺失首址 `0x0540`）；
   - 高簇 `0x10000–0x10100`：备份 1 页（256 B，HEX 636 B），补读 `0x10100` 冲突首址 `0x10190`；
   - 全跨度 258 页：备份 5 页 / 1280 数据字节 / HEX 3068 B（40 条 00 + 1 条 04 + 1 条 01 = 42 行），补读 253 页。

## 6.4 限制与说明

1. 仍未在本沙箱实际执行 `docker compose up --build`（无 docker CLI/daemon/sock，无 sudo）；
   已用与 Dockerfile CMD 等价的 gunicorn 命令完成真实 HTTP 验证，且新代码无新增第三方依赖。
2. 恢复会话与配包令牌一样存于单进程内存（TTL 1h、上限 32），Compose 沿用 `gunicorn -w 1`；多副本部署需改共享存储/签名令牌。
3. 页范围单次上限 65536 页（16 MiB 地址跨度），防止误填超大跨度；正常记录仪 Flash（≤ 数 MiB）远小于此。
4. 未做浏览器像素级截图（环境无浏览器）；页面为纯 HTML + 本地 CSS、**无 JavaScript**，所有交互（上传、切范围、下载）均为标准表单/链接，
   已通过 Flask test client 全分支与真实 gunicorn + curl 验证。
5. 恢复判定采用题目给定的保守取证模型：盲区区间内的数据即使校验正确也不采用（因绝对地址高 16 位失去依据）；
   单档完整覆盖、另一档无证据的页按「256 齐全且同址无冲突」判为可备份，并在表中标注 `单档补齐` 与每档覆盖字节数，
   供维修员判断证据强度；两档 256 地址全部互证的页标 `双读一致`。
