# 温度记录仪工具集（Flask · 离线）

本仓库提供两个相互独立、共用同一套 Intel HEX 基础设施的离线入口：

1. **参数配包工具**（`/`）：维修员更换参数前，上传「闪存读回档」和「参数补丁」两份 Intel HEX（只含 `00` 数据、`01` EOF、`04` 扩展线性地址记录），按绝对地址比对，自动判定擦页、生成擦写清单与可下载的配包 HEX，并在服务端完成模拟擦写回读。**该入口只接收通过整档校验的输入**（校验和/重叠/截断/非法类型任一错误即拦截、不出下载）。
2. **读回档恢复入口**（[`/recovery`](http://localhost:8000/recovery)）：当同一台记录仪两次读回的闪存档**都不完整**时，上传同一刷写状态下导出的两份读回 HEX，服务端容错合并两份证据；上传一次即可**反复选择页范围、无需重传**，逐 256 B 页判定哪些页可留作备份、哪些页必须重读，并为每个待补读页标出第一个缺失或冲突的绝对地址，下载只收录所选范围内「256 字节齐全且同址无冲突」页的恢复 HEX。

- 纯离线：页面无任何 CDN / 外部资源，CSS 本地提供，服务端只依赖 Flask（容器内另用 gunicorn）。
- 严格报错（配包入口）：校验和错误、地址重叠、截断/非法记录一律标明**文件名 + 行号**；补丁地址缺原值报出**绝对地址**；待擦页读回缺字节报出**首个缺口地址**。任何错误存在时**不生成下载**。
- 容错取证（恢复入口）：只采用校验通过且地址可确认的 `00` 记录；尾部截断不影响前面已确认数据；损坏的 `04` 或类型不明坏行使高地址失去依据，该行到下一条有效 `04` 之间的数据不采用。
- 页面直接列出：**擦除页地址**、**要写入的数据字节数**、**下载的 Intel HEX 文件大小**（配包）；**可备份页 / 需补读页清单与首个问题绝对地址**（恢复）。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
#   参数配包入口：http://localhost:8000/
#   读回档恢复入口：http://localhost:8000/recovery
```

镜像内已烘焙 `samples/` 样例；打开页面后可点样例卡片的「▶ 直接运行样例」，
或下载样例文件后用表单上传。健康检查：`curl http://localhost:8000/healthz` → `{"status":"ok"}`。

停止：`docker compose down`。

## 本地直接运行（无需 Docker）

```bash
python3 -m pip install --user -r requirements.txt   # 或在 venv 中安装
python3 -m app.server            # 监听 0.0.0.0:8000；可传端口参数：python3 -m app.server 8010
```

## 使用流程

1. 在记录仪上读出整片（或相关页）闪存，导出 Intel HEX → **闪存读回档**。
2. 准备参数补丁 HEX（只含 00/01/04；跨 64 KiB 用 04 记录切换高 16 位）→ **参数补丁**。
3. 页面上传两份文件，点「比对并生成配包」。
4. 检查结果页：
   - 擦除页地址（如 `0x0000`、`0xFF00`、`0x10000`）——烧录前先按这些页执行整页擦除；
   - 写入数据字节数与下载 HEX 文件大小；
   - 逐页清单（擦页写回完整 256 B 目标镜像；免擦页只写改动字节）；
   - 模拟擦写回读结果。
5. 点「下载配包 Intel HEX」，按清单擦页后烧入该 HEX。

## 读回档恢复入口（`/recovery`）

适用场景：温度记录仪两次读回的闪存档都不完整（尾部截断、坏行、04 损坏、局部缺页/冲突），
维修员需要知道**哪些页可以留作备份、哪些页得重读**。

### 使用流程

1. 打开 `http://localhost:8000/recovery`（主页顶部「📚 读回档恢复入口」横幅也可进入）。
2. 上传**同一台记录仪、同一刷写状态**下导出的两份 Intel HEX（字段 `readback_a` / `readback_b`，
   也兼容 `dump_a/dump_b`、`readback1/readback2` 及按表单顺序取前两个文件）。
   恢复入口是**容错解析**：文件含坏行不会导致整体失败，工作台逐行列出取证诊断。
3. 上传后建立内存恢复会话（token，1 小时 TTL、最多 32 个），初始显示第一个地址段页簇；
   在「选择要检查的页范围」表单中输入十六进制**页首绝对地址**（如 `0x0000`–`0x0500`、
   `0x10000`–`0x10100`，含两端页，自动 256 B 对齐），点「检查该范围」即可反复切换，**无需重传**；
   也可用页面上的页簇快捷链接、每页「只检查此页」链接。
4. 结果区给出三张统计卡（范围页数 / 可备份页数 / 需补读页数与问题地址总数）、
   备份 HEX 回读核对结果、**补读清单表**（每页第一个缺失或冲突绝对地址 + 两份文件行号与值）、
   可备份页表（含每档覆盖字节数与是否双读一致）及全部页明细。
5. 点「下载恢复备份 Intel HEX」：文件只收录**当前所选范围内 256 字节齐全且同址无冲突**的页，
   仅含 00/04/01 记录；下载前服务端已把生成 HEX 重新解析回读，逐地址核对地址与值一致。
   范围内没有可收录页时下载返回 `409`，页面不显示下载按钮。

### 恢复取证与判定规则

| 规则 | 实现（`app/recovery.py`） |
|---|---|
| 只采纳可靠记录 | 逐行解析；仅当记录结构完整、**校验和通过**、类型为 00/01/04、且高 16 位基址有依据时采纳 `00` 字节 |
| 尾部截断 | 最后不完整行（声明长度与实际不符/缺校验/缺 EOF）丢弃并提示；**此前已确认数据全部保留** |
| 坏校验数据行 | 校验和错误的 `00` 行仅跳过本行字节，不动摇高地址依据 |
| 损坏的 04 | 校验和错、长度非 2、或行截断/过长的 `04` → 高地址依据失效；从该行到**下一条有效 04** 之间的 `00` 数据一律不采用（`BasisGap` 记录行区间） |
| 类型不明坏行 | 无 `:`/非十六进制/短到读不出类型，或类型为 `02/03/05` 等不受支持记录 → 同样进入依据失效区间，直到下一条有效 04；到文件尾无有效 04 则盲区延续到尾 |
| 缺省基址 | 文件开头无 04 时按 Intel HEX 约定高 16 位 = 0 |
| 双档合并 | 两份文件的已确认观测按绝对地址合并；同一地址所有观测值一致才有共识值，否则记为冲突（含同档内重叠异值） |
| 页判定（256 B） | 页内 256 地址全部有证据且无冲突 → `backup`；否则 `reread` |
| 首个问题地址 | 按页内偏移升序取第一个缺失地址与第一个冲突地址中的较小者，标明 `missing`/`conflict` 及各来源文件行号、值 |
| 备份 HEX | 仅把 backup 页的 256 个共识字节交给 `build_hex_text`（32 B/记录、跨 64 KiB 自动 04、重算校验、EOF）；再用严格解析器回解析并逐地址比对 |
| 入口隔离 | 原配包 `/analyze`、`/api/analyze` 仍调用 `parse_hex_text` 整档严格校验；含坏行的恢复样例对其返回 422 |

内置综合样例 `recovery`（`samples/recovery_a_readback.hex` + `samples/recovery_b_readback.hex`）
覆盖全部上述坏行类型与互补/冲突/缺口场景，预期数字见 [`samples/README.md`](samples/README.md)。

## 判定规则

| 规则 | 实现 |
|---|---|
| 绝对地址 | `04` 记录数据作为高 16 位基址，与 `00` 记录的 16 位地址相加（Python 大整数，天然覆盖跨段） |
| 页大小 | 256 B，页起始 = `addr & ~0xFF` |
| 何时擦页 | 页内任一改动字节存在 `new & ~old != 0`（有位要从 0 改成 1）。NOR 闪存不擦除只能 1→0 |
| 擦后状态 | 整页 `0xFF`；待擦页必须 256 字节全部在读回档中，否则报最小缺失地址（首个缺口） |
| 擦页写什么 | 写回**整页目标镜像**：补丁地址取新值，其余 256 个地址取读回原值 → 同页其他数据不丢 |
| 免擦页写什么 | 只写发生变化且满足 `new & ~old == 0` 的字节（连续字节合并为数据记录，不跨 64 KiB） |
| 生成 HEX | 32 B/记录，跨 64 KiB 自动插 `04`，末尾 `01` EOF，校验和全部重算 |
| 模拟回读 | 先按擦页清单把页置 FF，再把生成 HEX 的数据字节写入模拟内存，逐地址核对：补丁=新值、其余=原值 |

## 错误与拦截

- 解析期（每份文件独立逐行收集，可一次看到全部问题）：
  - 校验和错误 → `文件名 第 N 行`，并给出正确校验字节；
  - 地址重叠 → 标明当前记录行与先前重叠记录行、重叠区间；
  - 截断 → 行内声明长度与实际十六进制字符不符、行不完整；文件缺 `01` EOF 也按尾部截断报最后一行；
  - 非十六进制字符、缺 `:`、不支持的记录类型（如 `02/03/05`）、04 长度非 2 等。
- 语义期：
  - 补丁地址在读回档不存在 → `补丁地址 0x........（补丁第 N 行）…没有对应原值`；
  - 待擦页读回有缺口 → 文件名 + 页地址 + **首个缺口地址** + 缺失字节数。
- 只要存在任一问题：HTML 结果页显示红色错误清单且**没有下载按钮/令牌**；
  JSON 接口返回 `422`。下载令牌仅在规划与模拟全部通过后写入进程内注册表（1 小时 TTL、最多 32 个）。

## HTTP 接口

| 方法/路径 | 说明 |
|---|---|
| `GET /` | 上传页（也接受 `POST /` 或 `POST /analyze` 的 multipart 上传）；主页含 `/recovery` 恢复入口横幅 |
| `POST /analyze` | 表单字段 `readback`、`patch`（兼容 `readback_file/flash_readback/patch_file/param_patch` 等字段名及按顺序的前两个文件），返回结果/错误 HTML |
| `GET /demo/<key>` | 直接运行内置配包样例：`cross64` / `truncated` / `gap` / `checksum` / `overlap` |
| `GET /samples/<file>` | 下载 `samples/` 内白名单样例文件（含 `recovery_a/b_readback.hex`） |
| `GET /download/<token>` | 下载成功配包 HEX（`Content-Disposition: attachment`，`X-HEX-Size` 为字节数） |
| `POST /api/analyze` | 同上传，返回 JSON；成功 `200`，有错误 `422`（含 `errors[].file/line/kind/address`） |
| `GET /api/demo/<key>` | 配包样例的 JSON 结果 |
| `GET /recovery` | 读回档恢复页：双文件上传表单 + 恢复样例 + 规则说明 |
| `POST /recovery/upload`（别名 `POST /recovery/analyze`） | 上传两份读回（字段 `readback_a`/`readback_b` 或等价命名/顺序回退），建立恢复会话并渲染初始页簇工作台 |
| `GET /recovery/s/<sid>?start=0x..&end=0x..` | 同一会话反复查询页范围并渲染工作台（无参数时用上次范围） |
| `POST /recovery/range/<sid>` | 表单方式切换范围（字段 `start`/`end`），与 GET 等价 |
| `GET /recovery/download/<sid>?start=..&end=..` | 下载当前范围的恢复备份 HEX；响应头 `X-HEX-Size`、`X-RECOVERY-BACKUP-PAGES`；无可用页 `409`，会话失效 `404` |
| `GET /recovery/demo/<key>` | 运行恢复样例（`recovery`）并 302 到带会话的工作台 |
| `POST /api/recovery/upload`（别名 `POST /api/recovery/analyze`） | 恢复上传 JSON：返回 `session_id`、两档取证摘要、页簇与初始范围报告 |
| `POST /api/recovery/range`（也支持 GET query） | 反复查范围；JSON/表单/query 均可，字段 `session_id` + `start/end`（十六进制页首或整数）或 `start_page/end_page`（页号） |
| `GET /api/recovery/session/<sid>` | 会话的两档摘要、页簇与上次范围 |
| `GET /api/recovery/demo/<key>` | 恢复样例的 JSON 结果 |
| `GET /healthz` | 健康检查 |

JSON 成功响应关键字段：`ok`、`erase_pages[].hex`、`inplace_pages`、`page_plans[]`、`changes[]`、
`write_byte_count`、`hex_size`、`hex_size_kib`、`simulation`、`download_url`。

## 目录结构

```
app/
  hexintel.py        # Intel HEX 严格解析（00/01/04 校验）、错误定位、HEX 生成
  planner.py         # 配包：绝对地址比对、擦页判定、清单生成、模拟擦写回读
  recovery.py        # 恢复：容错逐行取证（坏 04/不明坏行盲区）、双档合并、256B 页备份/补读判定、HEX 回读核对
  server.py          # Flask 路由：配包路由 + /recovery 恢复会话/范围/下载/JSON API、样例、令牌/会话注册表
  templates/index.html      # 配包页（含 /recovery 入口横幅与顶部链接）
  templates/recovery.html   # 读回档恢复工作台（上传、逐行诊断、范围反复选择、补读清单、下载）
  static/app.css
samples/             # 5 组配包样例（3 个必需场景 + 校验和/重叠）+ 1 组综合恢复样例（2 文件）
scripts/make_samples.py   # 确定性再生成全部样例（含恢复样例）
scripts/verify_delivery.py # 交付前 60 项端到端自检（配包 30 + 恢复 30）
tests/                # 49 个 pytest 用例（hexintel 9 / planner 7 / server 10 / recovery 23）
Dockerfile / docker-compose.yml / requirements.txt
DELIVERY.md          # 交付说明：需求对照、实测结果、未完成项
```

## 测试与自检

```bash
python3 -m pytest tests/ -v          # 49 个用例
python3 scripts/verify_delivery.py  # 60 项规则 + HTTP + 独立模拟闭环（含恢复全链路）
```

最近一次实测结果见 `DELIVERY.md`。
