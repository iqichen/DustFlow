# DustFlow

**当前版本：v1.5.1**

通过 Qwen Code Desktop 使用本机 Windows 上的 Qwen 模型。实测设备为 RTX 5070 Ti Laptop 12 GB、32 GB 内存，16 GB 设备尚未验证。显存预留、CPU 线程和功耗策略以本机部署为准。

Qwen Code Desktop → DustFlow（仅本机）→ llama.cpp。客户端和模型负责工具、思考和任务结束判断。DustFlow 转发请求和流式输出，管理启动、单槽排队、缓存复用和空闲卸载。默认 35B 示例使用 96K 上下文、Q8 KV、MTP 2 和高思考档。DustFlow 不改写提示词，不裁剪聊天记录。客户端仍可能在长会话中自行压缩。

**已部署用户**　在项目目录先运行 `.\DustFlow.cmd doctor --json` 和 `.\DustFlow.cmd status --json`。状态为 stopped 时双击 DustFlow.cmd 或运行 `.\DustFlow.cmd start --json`。如果已有本项目受管旧实例，等所有任务结束后再执行 `.\DustFlow.cmd restart --json`。重复 start 不会重载 Python 文件。打开 Qwen Code Desktop，从目标项目根目录新建会话，选择主模型 `qwen4-35b`。见[首次使用和退回步骤](PROJECT_GUIDE.md)及[开发记录](DEVELOPMENT.md)。

## 柒尘与命令行调用

从任意目录使用 DustFlow.cmd 的绝对路径，无需激活虚拟环境。以下示例在项目根目录运行。双击时不带参数，默认后台启动，成功后窗口自动关闭。

~~~powershell
.\DustFlow.cmd doctor --json
.\DustFlow.cmd start --json
.\DustFlow.cmd status --json
.\DustFlow.cmd benchmark --json
.\DustFlow.cmd restart --json
.\DustFlow.cmd stop --json
~~~

- 柒尘直接调用 start 即可。首次等待模型就绪，重复调用同模型返回 changed=false，不会重复加载或唤醒休眠实例。要应用新配置用 restart，它会先检查配置和分片，再等待旧实例退出。stop 可重复调用。启动与停止每阶段默认等待 120 秒，可用 --timeout 调整。超时后先查 status，后台操作可能仍在进行。
- 管理命令以及 list、check、--version 支持 --json。只解析标准输出的一条 JSON。进程退出码 0 表示命令成功，1 表示运行错误，2 表示参数错误。成功时含 ok、version、action，失败时含 ok=false、version 和 error。version 是调用端版本，server_version 才是运行中的服务版本。前台 serve 使用普通日志。
- status 的 state 可能为 stopped、starting、ready、sleeping 或 unavailable。查询成功不代表已就绪。managed=false 且端口有服务时，请先手动退出旧实例，避免误停其他程序。doctor 检查本地配置、依赖导入、权重文件头和运行库路径，并返回 service 状态。它不会加载模型或验证显存容量。
- benchmark 使用当前模型做一次短问答，返回 first_visible_s、total_s、timings 和 preview，会唤醒模型并改变缓存。仅在空闲时显式调用。自定义配置请在每条命令上都传 --config 和相同文件路径。

## 模型目录

示例假定项目在 `projects/DustFlow`，权重在与 `projects` 同级的 `model`。每款模型一个目录，同一模型的不同量化、分片和视觉投影文件放在一起。配置显式指定权重文件，避免误选同目录下的其他版本。升级时保留已有 local.json，若移动过模型，请更新 path 后运行 check。

~~~text
model/
  Qwen4-35B-A3B/
    Swift-Qwen4-35B-A3B-Uncensored-Heretic-UD-IQ4_XS-00001-of-00002.gguf
    Swift-Qwen4-35B-A3B-Uncensored-Heretic-UD-IQ4_XS-00002-of-00002.gguf
projects/
  DustFlow/
    local.json
    runtime/
~~~

## 启动

1. 本机使用 Windows、Python 3.12 和支持当前模型与启动参数的 llama.cpp。启动器优先读取 `DUSTFLOW_LLAMA_DIR` 指定的绝对目录，其次检查 `D:\Env\llama.cpp` 和 PATH。仅把文件放入 runtime/ 不会自动选中该目录。新安装时在项目根目录执行 `python -m venv .venv` 和 `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`。已有环境无需重装。
2. 将 example.json 复制为 local.json，保留需要的模型并修改 path 和 default。路径相对于配置文件所在目录，也可写绝对路径。分片模型只填第一片，所有分片放在同一目录。已存在 local.json 时直接编辑即可。
3. 执行以下命令。双击 DustFlow.cmd 在后台启动默认模型。serve 保留前台日志，供排查启动失败时使用。

~~~powershell
python dustflow.py list
python dustflow.py check
python dustflow.py serve
~~~

看到与当前版本相符的 ready 提示后即可使用。网关启动后收到的推理请求会等待后端就绪。用 Stop.cmd 或 `python dustflow.py stop` 通知当前 Windows 会话中配置端口对应的 1.x 实例退出，等待当前推理和待保存的快照完成。使用自定义配置启动时，停止也要指定相同的 `--config`。Ctrl+C 可中断服务，可能丢失待保存进度。

服务按 `idle_minutes` 的配置在连续空闲后自动卸载模型（默认 30 分钟，0 禁用），进程和本机地址保留。下次推理请求会触发重新加载，首段正文需要额外等待。客户端仍需发送对话历史。运行库需支持 `--sleep-idle-seconds` 和 `--slot-save-path`。连接启动器显示的地址，后端日志中的随机端口供内部使用。

## Qwen Code Desktop 配置

在 Desktop 0.29.10 上验证了 [本地配置示例](qwen.example.json) 中的模型条目。退出桌面端，在 `%USERPROFILE%\.qwen\settings.json` 合并示例中的字段，保留已有提供商和个人设置。将 `DUSTFLOW_LOCAL_KEY=local-only` 添加到同目录的 `.env`（本机占位值）。示例关闭自动记忆提取以减少额外推理，会停止自动提炼跨会话记忆，按需保留原设置。若已配置好，无需重复操作。

主模型 ID、端口和上下文长度应与 local.json 一致。当前 [客户端示例](qwen.example.json) 的 `Qwen4 35B Swift` 使用 `qwen4-35b`、high、98,304 上下文和 4,096 输出上限。`compactionModel` 使用 `qwen4-35b-compact`，摘要上限 20,000。8,192 是 `truncateToolOutputThreshold`。本轮验证使用 Desktop 0.32.0 随附的 CLI 和临时用户目录，实际显示名称可不同。已部署用户只需核对，不要覆盖全局文件。

## 前缀复用和 SSD 缓存

冷槽遇到符合条件的多段文本首轮时，DustFlow 从实际模板中定位第一段长文本，在其末端附近预填并丢弃一个生成 token，再发送完整请求。切工作区时，后端有机会从此处接着算。已恢复的快照、已有历史、图像和短输入跳过预填。收益取决于共享前缀，首次可能稍慢，恢复点会占用额外内存。可用 `python dustflow.py serve --prefix-checkpoint 0` 关闭。复用节省计算，输入仍然计入窗口。

纯文本正文合计至少 4096 字符时可使用 SSD 快照。首条用户消息为多段文本时，用全部分段计算标识，且有助手历史后才参与读写。普通字符串沿用前 2048 字符。多媒体、`store: false`、`cache_prompt: false` 跳过快照。用 `python dustflow.py serve --no-disk-cache` 可完全停用快照读写，已有文件保留。

回答后等待 10 秒空档，追问取消尚未开始的保存。若立即切到另一段可识别的聊天，网关会尝试在切换前导出。导出期间需要排队，之后文件提交可与推理重叠。已有快照时，同一候选在 180 秒内通常不重复写入。内存跟踪按 `cache_mib` 预算估计，没有显式预算时最多跟踪三组。切回已从内存淘汰的聊天时，网关按模型、运行库、参数和首条用户消息选择候选，后端核对可复用的 token。

缓存位于 `%LOCALAPPDATA%\DustFlow\cache-v2`。当前 `Store` 直接将 `pending.slot` 替换为目标 `.slot` 文件。启动和提交时按容量及 7 天未用期限清理，默认上限 4 GiB，`example.json` 设为 8 GiB，实际以 `cache_limit_mib` 为准。写入还需要中转空间。仅允许一个实例使用同一目录。

**隐私说明**　当前版本的磁盘快照为明文，可能包含可还原的对话信息，应用层没有加密。不要共享或上传这些文件。若不希望读写磁盘快照，在服务停止时使用 `.\DustFlow.cmd start --no-disk-cache --json`，运行中的自有实例须等任务完成后用 `restart --no-disk-cache --json` 才会生效。用 `status --json` 确认 `cache.enabled=false`。该命令不删除旧快照，也不改变下次普通启动的默认配置。

## 客户端

默认 Base URL 为 http://127.0.0.1:1260/v1。模型 ID 使用当前配置的键名，可通过 GET /v1/models 确认。无鉴权，请勿转发到公网。示例使用 PowerShell。

~~~powershell
$base = 'http://127.0.0.1:1260/v1'
$id = (Invoke-RestMethod "$base/models").data[0].id
$body = @{model=$id;messages=@(@{role='user';content='Reply only with OK.'})} | ConvertTo-Json -Depth 5
Invoke-RestMethod "$base/chat/completions" -Method Post -ContentType application/json -Body $body
~~~

## 配置

顶层 default 为默认模型 ID，port 为端口，models 定义可用模型。使用 --config 指定其他配置。check 检查所选模型的文件头、分片、参数和运行库路径，打印启动命令。它不加载权重，也不保证运行库能识别该架构或内存足够。

每个模型的 options 均可省略。默认单槽、8192 token、启用 llama.cpp 自动适配。CPU 线程、思考行为和缓存格式默认由后端决定。

| 选项 | 用途 |
| --- | --- |
| context | 单槽上下文长度，包含输入和输出 |
| reserve_mib | llama.cpp 自动分配时的显存预留目标，单位 MiB |
| cache_mib | llama.cpp 提示缓存上限，单位 MiB，不含全部运行内存 |
| kv | f16、q8_0 或 q4_0，同时启用 Flash Attention |
| threads、batch_threads | 生成、预填充线程数 |
| ubatch | 物理微批大小 |
| mtp_tokens | 使用模型内置的 MTP 层推测生成，每步最多起草 1 至 3 个 token。省略或设为 0 可关闭。切换时旧 SSD 快照自动隔离 |
| cpu_moe | 指定放在 CPU 上的前若干层专家，仅适用于 MoE |
| reasoning | on、off 或 auto |
| effort、reasoning_budget | 思考强度和 token 预算，取决于模型模板及后端支持 |

## Qwen4 示例权重

当前 `example.json` 指向 Swift Qwen4 35B UD-IQ4_XS 的两个分片，只在配置中指定首片。请勿套用其他量化的校验值。权重和运行库均不随源码分发。下表仅保留早期 SC117 UD-Q3_K_XL 的历史校验值。

| 分片 | SHA-256 |
| --- | --- |
| UD-Q3_K_XL 第一片 | 4abe69b9844d2e5ec4f1eb91af014cf32d789277d19cc67126c8b149ce5bc9e7 |
| UD-Q3_K_XL 第二片 | 419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4 |

## 复杂任务与压缩验证

[跨项目试用及回滚](PROJECT_GUIDE.md) 说明如何只迁移当前项目指引和[空白任务记录](TASK_STATE.example.md)，以及在真实任务卡顿时如何用 `task_metrics.py` 只导出指定时间段的数字及状态。项目指引依赖客户端加载、模型执行和写入授权。

[项目工作约定](QWEN.md) 引导模型先用足够的证据回答，按需读长文件，在允许写入时用 [任务记录](TASK_STATE.md) 保留目标、结论和未完成项。这是项目级指引，在其他工作区不会自动生效。摘要请求仍由 Qwen 发起。对 `qwen4-35b-compact`，当客户端明确传入 `chat_template_kwargs.enable_thinking=false` 且顶层和模板内都没有指定 `reasoning_effort` 时，网关只在模板内补 `reasoning_effort=off`，避免继承主模型的 high。普通任务的思考设置不变。

在已安装 Qwen4 35B、配置好 `local.json` 且没有推理服务运行时，逐条运行下面的命令。每次加载一次模型。探针使用 Desktop 自带 CLI、临时用户目录、合成报表和独立端口。它关闭磁盘快照并将后端日志放在临时目录。长测需要数分钟和充足的空闲内存。

~~~powershell
.\.venv\Scripts\python.exe task_probe.py 'D:\Agents\Qwen Code Desktop' --mode baseline
.\.venv\Scripts\python.exe task_probe.py 'D:\Agents\Qwen Code Desktop' --mode guided
.\.venv\Scripts\python.exe task_probe.py 'D:\Agents\Qwen Code Desktop' --mode long
~~~

要测首答前必须查多份资料的任务，在上述命令中选用 `--mode focused --investigation`。该模式允许读取和检索，需从索引找出 12 份分区报告，正确结果为东区 800 笔失败 12、西区 200 笔失败 8，合计 2%，按严格门槛回滚。保留 `--investigation`，将模式改为 `baseline` 可测无指引且只有文件读取的基线，`guided` 加入项目指引，`paged` 再把临时项目默认读取行数设为 60。行数限制仅用于对照。

前两组分别省略和加载项目指引。长测先运行有指引的任务，再通过标准输入追加归档，恢复同一临时会话，检查一次自动压缩及六项事实。探针核对关键词和停止原因，需人工复核回答含义。`answer_s` 从调用 CLI 到最终回答返回，包含工具调用，不含模型启动。`compact_before_answer` 统计此前的摘要请求数。网关日志按单次请求计算，`ttft_ms` 包含推理或工具增量，`first_text_ms` 只计首段非空正文，可能只是进度说明。非流式响应只能在接收完毕后统计。若收到后端响应，`http_status` 记录其状态码。后端断开或传输残缺会标记 `backend_disconnected=true`，响应头前断开返回 502。已经转发响应头时直接结束连接，不把中断伪装成完整回复。

### 多文件 SQL 修复与两次压缩

先确认没有其他模型运行，并留出内存。每组独立启动 35B，串行执行。每组从第一次调用 CLI 起设 25 分钟预算，单次 CLI 最多 9 分钟。建议插电运行。工具白名单只加入读取和检索，不让模型执行系统命令。两组都保留摘要参数兼容修复。

~~~powershell
.\.venv\Scripts\python.exe -B -X utf8 repair_probe.py 'D:\Agents\Qwen Code Desktop' --mode baseline
.\.venv\Scripts\python.exe -B -X utf8 repair_probe.py 'D:\Agents\Qwen Code Desktop' --mode guided
~~~

1. `repair_case.py` 生成临时订单报表工程。模型交付两个完整查询，宿主在只读授权的 SQLite 内存库中核对 8 个场景，通过后才写入临时工程并重测。最多两次提案。首次 `acceptance` 且 `errors` 为空的 `elapsed` 是可用交付时间，含 CLI 和验收，不含服务启动。
2. `repair_probe.py` 两次追加长归档，由客户端自然决定何时压缩。两次之间修改两个标识并新增一个。检查两次摘要均自然停止、新摘要哈希变化、后续主请求包含闭合标签且长输入明显缩短。未触发时只补一次归档。超过两次压缩、摘要失败或交付前压缩时停止该组。
3. 基线组不装入项目指引、不将记录保存在工作区。引导组载入本项目 `QWEN.md`。模型在两组都回答交接请求，引导组由宿主把模型原文写入临时 `TASK_STATE.md`。同一摘要分支依次测闭卷、可查源文件、可查任务记录（仅引导组）。`recall.correct` 逐键核对标识。摘要里出现某值只代表文本包含，不能证明模型能选对最新值。
4. 引导组另在两个全新用户目录重建修复后的工程，唯一的资料差异是是否提供同一份模型记录。`fresh` 单列这项恢复实验，不计入 `done` 的会话内总耗时。标识命中不能替代对文字说明和授权范围的人工审核。所有数据均为合成，脚本不会提交、部署或更改日常配置。

### 单次指令下的多模块修复

以下探针需要 Windows 和可用的 `nvidia-smi`，仍需独占本地推理服务。三个模式都使用相同的临时 Parcel Relay 工程和同一条指令。每次各自启动服务，请串行运行。

~~~powershell
.\.venv\Scripts\python.exe -B -X utf8 relay_probe.py 'D:\Agents\Qwen Code Desktop' --mode baseline
.\.venv\Scripts\python.exe -B -X utf8 relay_probe.py 'D:\Agents\Qwen Code Desktop' --mode guided
.\.venv\Scripts\python.exe -B -X utf8 relay_probe.py 'D:\Agents\Qwen Code Desktop' --mode brief
~~~

- `baseline` 无项目指引，`guided` 加载当前 `QWEN.md`。两者的回放工具默认附带详细轨迹，允许模型显式选 `detail=false`。`brief` 加载相同指引并把工具默认值改为摘要，仍可请求详情。历史对照见 [开发记录](DEVELOPMENT.md)。
- 客户端只启用内置读文件、检索和本地 lab 工具。模型需查明 3 个模块的异常，在临时工程合并配置，修复前后各跑 15 个分片，再通过独立验收。工具只接受受限配置和项目记录，执行受信测试代码。每个分片都跑完 24 个队列，完整轨迹只存于临时工程。摘要保留失败数、首个差异和轨迹路径。
- `first_correct_s` 是事后重验发现首个正确配置的时间，`signoff_s` 是验收通过的时间。`total_s` 从调用 CLI 到拿到完整回答或停止，含工具和启动 CLI 的时间，不含模型加载。`accepted` 检查签核、指引状态、正常停止、进程退出及四个必填标识，仍须对照契约人工核查措辞。`output_chars` 只统计 lab 的返回字符，不含内置工具或协议包装。
- 探针限制 45 轮、80 次 lab 操作和约 24 分钟，发现第三次压缩时停止。每约 20 秒检查 GPU 温度与可用内存，达到 82°C 或连续三次低于 320 MiB 时停止。命令不会自动切换性能档位。

### 检查摘要是否漏掉关键事实

使用 [跨项目试用及回滚](PROJECT_GUIDE.md) 中的最小复现命令。`transfer_probe.py` 的三种题面都可分别加 `-baseline` 或 `-guided`。两组的工具权限和题面相同。前者没有项目指引，后者复制当前 `QWEN.md`。均为独立冷启动、单个用户请求、使用真实 Desktop CLI 的只读合成任务。

- `verify` 运行 640 个仓库用例。首条失败以外的三个失败和跳过项工单都在回传范围之外，需从完整日志补读。独立核对 9 项，另查 JSON 结构和是否确实跑过验收。
- `routes` 核对 6 份站点日志和总数，含乱序修订、过期和草稿。严格匹配每个站点三列的业务值、状态及依据。`schema` 只在契约增加一行字段顺序，考察格式歧义对结果的影响。
- `first_text_s` 是从 CLI 启动计的网关首段正文时间，可能早于工具完成。`total_s` 是 CLI 结束时间，`delivered_s` 仅在通过验收时给出。`evidence_result` 仅记录每个预先定义的合成编号第一次出现在模型输入的哪一条工具结果。编号出现不能证明模型正确理解。重复数按工具名及完整参数相同计，不包含部分重叠。

### 排查实际等待

记下任务开始、首次可用回答和结束时间，针对同一时段的网关数字指标核对。用 `queue_ms`、`prime_ms`、`ttft_ms`、`first_text_ms` 和 `total_ms` 区分排队、预热、首段输出与整次请求。按模型名区分主请求和压缩，检查 `http_status`、`finish_reason` 及压缩后主请求的 `prompt_tokens` 是否回落。若同时有多个会话，仅凭时间不能准确归组。

可缓存的纯文本主请求另有 `tool_messages`、`tool_chars` 和 `largest_tool_chars`，分别为当前输入中工具结果条数、文本总字符数和最大单条长度。它们不记录工具名和正文，缺失表示未统计。每次请求都包含当时保留的历史，不要跨请求相加。单条不大但总量持续上涨时，优先检查批量测试是否回传了每条成功日志。不要用单个请求的首段输出代替任务交付时间。

## 测量

先停止日常服务。在项目根目录运行下方验收脚本，参数为 Desktop 安装目录。脚本会加载 35B，在临时用户目录及两个空工作区，调用桌面版自带 CLI 测中文回答、读文件计算通过率和切回原工作区。三次请求计时包含 CLI 启动及工具调用，排除模型加载。加 `--reference` 可关闭额外前缀和 SSD 缓存做对照。测量时不要另启推理服务。

~~~powershell
.\.venv\Scripts\python.exe acceptance.py 'D:\Agents\Qwen Code Desktop'
~~~

在服务空闲时另开终端运行。探针会使用唯一槽位并改变缓存。自定义端口时传 --port。

~~~powershell
python probe.py
python probe.py --cache-test
python probe.py --interleave-test --limit 32
.\.venv\Scripts\python.exe -m unittest
~~~

first_visible_s 从发送请求计到第一段正文，包含模型思考耗时。total_s 是整次流式请求耗时。timings 为后端返回的计时。缓存测试连续发送两条共享长前缀的合成请求，预期依次回答 GREEN 和 BLUE。短样本不能代表完整客户端任务或满窗口稳定性。单元测试不加载模型。

交替测试在上述两条请求后插入一条无关短请求（RED），再回到长前缀（BLACK）。比较 BLUE 与 BLACK 的 first_visible_s、cache_n（复用量）及 prompt_n（新增处理量）。建议从新启动的空闲服务开始。Q3 示例的提示缓存上限为 768 MiB，已验证可保留这组请求的长前缀。更长的会话或更多客户端仍可能触发淘汰。

