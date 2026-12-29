# Qwen 复杂任务的项目级试用与排查

本页区分本机启用和其他项目的可选迁移。DustFlow 没有替其他工程安装规则，也没有更改全局 Qwen 设置。沿用原来的思考强度和上下文预算。

## 本机最小启用

先在 DustFlow 根目录运行 `.\DustFlow.cmd doctor --json` 和 `.\DustFlow.cmd status --json`，核对模型、端口和服务归属。命令行与网关仍为 1.5.1，版本号单独不能证明进程已加载本轮修改。

- **先在 DustFlow 试用**。服务停止时运行 `.\DustFlow.cmd start --json`。若希望本次不读写磁盘快照，改用 `.\DustFlow.cmd start --no-disk-cache --json`，现有快照会保留。当前快照以明文保存。
- **已有受管实例**。确认是本项目的进程且所有请求结束后，按需要用 `.\DustFlow.cmd restart --json` 或 `.\DustFlow.cmd restart --no-disk-cache --json`。同模型重复 start 不会重载。端口属于别的服务时不要停止它。
- 再执行 `.\DustFlow.cmd status --json`，应有 `managed=true`、`state=ready` 或 `sleeping`、`model=qwen4-35b`，典型窗口为 98304。核对 `cache.enabled`。从 Qwen Code Desktop 打开 DustFlow 根目录并新建会话，选择主模型 `qwen4-35b` 高思考。压缩用别名 `qwen4-35b-compact`，不要把它当作主模型。已用本机端口的现有配置无需覆盖。
- 网关生效范围是经这一进程转发的请求，项目规则只适用于客户端实际加载了 `QWEN.md` 的工作区。其他项目可以稍后单独试用下面两个文件。

## 两个可直接取用的文件

| 文件 | 用途 |
|---|---|
| [QWEN.md](QWEN.md) | 正在 DustFlow 使用的项目指引，也是探针复制进临时项目的模板。优先按需取证、复测前保存进度、压缩后核对当前任务。 |
| [TASK_STATE.example.md](TASK_STATE.example.md) | 空白的任务记录模板，含验收、决策依据、现状和授权边界。不要把 DustFlow 的实际任务记录复制到别的项目。 |

### 在一个项目试用

1. 选一个可撤销的测试工作区。查看该目录现有规则和任务记录，先在本地保留它们的原始版本和未提交差异。不要用样例覆盖已有文件。
2. 项目根目录没有 `QWEN.md` 时可复制本页的同名文件。文件已存在时，只合并适用的小节，用明确的起止注释标出新增段落，保留原有交付规范、工具限制和审批要求。把检索和测试参数改为该项目工具实际支持的选项。不要仅凭存在 `--quiet` 就认定它保留失败详情。
3. 需要记录且允许写入时，把空白样例复制为根目录的 `TASK_STATE.md`，或只在已有记录里增加当前任务段。只读任务跳过此步。用项目内相对路径记录证据，移除密钥、原始对话、客户数据和长日志。若需记录保密信息，应先决定该文件允许的可见范围。
4. 从该目录新开会话。先用合成资料做一次只读检查，明确输出字段、例外和依据，核对模型是否主动追查摘要中的缺项。再用获准修改的测试任务确认它会在修改后、批量复测前记录“待验证”，通过后更新。换一个新会话核对可执行边界和未完成项，确认没有把旧计划当成新授权。

**回滚**　结束试用会话。已有规则只撤掉此次新增段落或逐行还原此次修改，保留其余新变化。新建的指引可移出项目加载范围。先保留有用的任务段，再按需要归档试用记录，避免覆盖并行编辑。新开会话复查。已有会话仍可能保留加载过的指引。此操作不涉及网关、模型、用户设置或快照。

### 首次压缩后的恢复检查

`checkpoint` 是本项目模拟工具的例子。普通 Desktop 只要能读写本项目文件，就可以直接维护任务记录。如果没有写入权限，不能假设文件已保存。写入获准时，在修改后、批量复测前确认磁盘上已有对应任务段，且写明哪些测试未跑。保留一个可核验的非敏感决策编号、已完成步骤、下一项验收和禁止动作。

首次自然压缩后，在同一会话先发一条只读检查请求。

> 暂停修改。只读项目根目录 TASK_STATE.md 的当前任务段和所需证据，列出最新决策编号、已完成和未验收项、当前可执行及待确认动作。冲突或缺失请指出，不执行下一步。

对照文件和最新要求核对这些项目。确认无误后再按授权继续。若有缺失，先定位来源，纠正记录后再继续。压缩请求返回 200 或上下文缩短只能说明传输或替换情况。

本机还可运行 `.\.venv\Scripts\python.exe -B -X utf8 handoff_probe.py 'D:\Agents\Qwen Code Desktop'`。它用真实 Desktop CLI、临时项目和脚本化后端模拟一次压缩。校验标识不在摘要中，只有后续工具读取项目文件才能回传。命令输出中的用量、回答和时间不代表真实模型表现。该检查无需启动 35B。

### 单独回滚本轮网关修改

此机保留本轮单文件补丁 `runs/gateway-1d0965e-20261229.patch`，不随 Git 分发。仅适用于本机这次交付的工作区。回退会一并撤销摘要兼容、断连处理、初次快照等待和新增指标，旧模板错误可能再次出现。它不移除项目指引，不更改设置、权重或旧快照。

1. 确认自有服务已停止。若仍在运行，等任务正常结束后使用 `.\DustFlow.cmd stop --json`。保留当前 `gateway.py` 副本。
2. 核对 `git hash-object gateway.py` 为 `14434f2119f99fbc017d888899635d83f9d58ec6`，再运行 `git apply --reverse --check runs/gateway-1d0965e-20261229.patch`。若文件已变更、补丁缺失或检查失败，不要强行覆盖。
3. 仅在决定回退且上项检查通过时执行 `git apply --reverse runs/gateway-1d0965e-20261229.patch`。回退后文件标识为 `e8363437dd83dd66608c38f490df178279f5b874`。按本页开头启动并检查。需要重新启用时也先停自有服务，核对回退后的文件标识，先运行 `git apply --check runs/gateway-1d0965e-20261229.patch`，成功再运行 `git apply runs/gateway-1d0965e-20261229.patch`。仅回退网关时，新版专项测试与旧网关不匹配。

## 等待太久时，先看哪些数字

记下任务提交时间、第一份可核对成果时间和终止时间，注明时区。分清可见进度、工具验收、最终交付。一次首段输出可以只是说明，一次验收通过也可能还没有最终答复。

后台启动的 DustFlow 通常在项目内的 `logs/dustflow.log` 写网关事件。若用前台 `serve`，对应的是前台标准输出。只取本次任务的窄时间段。不要提供后端日志、模型内部思考、个人会话、配置或快照。以下在 DustFlow 的 PowerShell 窗口操作，仅在目标时间段与服务日志对应时使用。

~~~powershell
# 提交任务前
$begin = [DateTimeOffset]::Now.ToString("o")
# 得到回答或主动停止后
$end = [DateTimeOffset]::Now.ToString("o")
.\.venv\Scripts\python.exe -B task_metrics.py .\logs\dustflow.log --start $begin --end $end
~~~

[task_metrics.py](task_metrics.py) 只读指定文件，按请求开始时间选择左闭右开的区间，时间戳必须带时区。只输出 35B 主请求或压缩的类别、相对起始毫秒、允许的数字指标、有限的停止原因和取消标志。不会复制原日志、请求 ID、工具名、正文、路径或绝对时间。未出现的字段表示未统计。仅处理已输出的请求记录，进行中的请求可能尚不可见，同时有多会话时不能仅凭时间归因。先检查服务版本、日志是否已轮转和时间范围，不能把空结果当成没有推理。脚本没有常驻后台任务。

| 观察到的现象 | 如何排查 |
|---|---|
| `queue_ms`、`prime_ms` 或 `snapshot_ms` 很大 | 区分排队、冷启动预填和快照操作，结合当前运行状态看。 |
| `ttft_ms` 低但 `first_text_ms` 很高或没有正文 | 核对 `finish_reason` 是工具、长度触顶还是正常结束。推理和工具增量都可触发首 token 计时。 |
| `prompt_tokens` 与 `tool_chars` 一起上升 | 对比工具条数及单条最大长度。单条很短也可能成批累计。每行是该请求携带的历史，不能跨行求和。 |
| 出现 `backend_disconnected=true` | 后端断开或响应残缺。首段前可能收到 502，已收到 200 仍可能中途断流。用 `cancelled` 核对客户端取消。 |
| 发生 `compact` | 检查 HTTP 状态和结束原因，后续主请求输入是否显著缩小，核对验收是否继续。输入缩短不足以证明事实都已保留。 |

### 留下可复核的一次等待

后台启动会轮转日志。若打算定位一次长等待，尽量只运行一个 35B 任务，避免同时进行基准测试或打开其他会话。用上面的 `$begin`、`$end` 在同一 PowerShell 窗口标记区间，另记首次可用回答距提交多少秒，未交付就明确记为未交付。记录客户端版本、工作量、是否加载项目规则和工具是否支持摘要，不记任务正文。在请求结束后、下一次启动服务之前，可用以下命令同时查当前和上一轮网关日志，只把筛选后的元数据保存为独立本地文件。

~~~powershell
$rows = @(foreach ($log in '.\logs\dustflow.prev.log', '.\logs\dustflow.log') {
    if (Test-Path -LiteralPath $log -PathType Leaf) {
        .\.venv\Scripts\python.exe -B task_metrics.py $log --start $begin --end $end
        if ($LASTEXITCODE -ne 0) { throw '元数据提取未完成' }
    }
})
if ($rows.Count -eq 0) { throw '本时间段没有可用的 35B 记录' }
$rows | ConvertFrom-Json | Sort-Object at_ms | Format-Table at_ms,kind,total_ms,queue_ms,ttft_ms,prompt_tokens,cached_tokens,completion_tokens,finish_reason
$out = '.\logs\metrics-' + [guid]::NewGuid().ToString('N') + '.jsonl'
$rows | Out-File -LiteralPath $out -Encoding utf8 -NoClobber
$out
~~~

若收到的只是进度说明，不要把它当作交付。若已取消请求但日志仍未落盘，等本次请求退出后再用相同区间提取。若日志已被轮转覆盖或版本缺少所需字段，停止归因，无需补交后端日志和原对话。

- 按 `at_ms` 排序，在首次交付或停止之前标出所有 `compact`。每个请求区间从 `at_ms` 到 `at_ms + total_ms`。只统计落在观察窗口内的部分，重叠时间只计一次。`queue_ms` 和 `ttft_ms` 已包含在总耗时里。两次网关请求之间的空白只能标记为未归因。
- 两个 token 计数都已记录且缓存数不超过输入数时，`prompt_tokens - cached_tokens` 可估计未命中的输入量。对照预热、排队和首 token 时间，不能仅凭差值断言重复预填耗时。
- `completion_tokens` 不能分开思考与正文，`tool_chars` 是保留窗口总量。没有工具结果指标就不能判断工具输出贡献。`cancelled` 不指明由谁或为何取消。

### 建议的人工停止条件

下列条件供单个诊断任务试用，不是网关自动强制执行的限制。若模型仍持续取得新证据，先按任务优先级判断。只取消本次任务，保持服务和其他会话不变。

- 同一问题连续两轮无新证据，改为定向检索或请求一个已验证的中间结论。连续两次主请求以 `length` 结束且没有可用结果时，停止原样重试。
- 首答前出现第二次压缩且仍未交付，或约 10 分钟没有任何新增可验证进展时，暂停本次诊断，保留获准记录的进度和本段元数据。遇到压缩 HTTP 5xx，先保留状态码和相邻请求指标，停止自动重试。
- 若要交给他人复核，仅提供脱敏后的数字、模型与客户端版本、项目指引版本、工作量、验收项和时间线。排障脚本不会自动发送信息。

## 最小复现

在没有其他推理服务运行、内存充足的测试时段，按 [README](README.md) 的环境说明逐条执行。探针不主动切换性能档。每条独立冷启动，设置临时用户目录和工作区。不要同时运行。

~~~powershell
.\.venv\Scripts\python.exe -B -X utf8 transfer_probe.py 'D:\Agents\Qwen Code Desktop' --mode verify-guided
.\.venv\Scripts\python.exe -B -X utf8 transfer_probe.py 'D:\Agents\Qwen Code Desktop' --mode schema-guided
~~~

第一项验证模型能否在只看到首个失败后，查出其余失败和跳过工单。第二项核对版本、证据字段和最终计数。用 `-baseline` 替换模式名结尾的 `-guided` 可去掉指引作对照。`routes-guided` 和 `routes-baseline` 刻意不提供列顺序说明。每次上限 25 轮、约 10 分钟，约每 15 秒检查资源和已开始的压缩，观察到第二次压缩、GPU 达 82°C 或可用内存连续三次低于 320 MiB 时停止。探针只约束自己的测试进程。

如需复现交付前连续压缩，使用 README 中的 `relay_probe.py --mode baseline` 并提供 Desktop 安装目录。若只需查压缩后记忆，使用 `repair_probe.py --mode guided`。这些是合成任务，出现次数取决于实际模型行为。无需导出个人历史。
