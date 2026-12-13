# DustFlow 1.1.0

在 12 GB 或 16 GB 显存的 Windows 电脑上，通过 Qwen Code Desktop 使用本地 Qwen 模型。1.1 提供 Qwen4 35B 的单模型管线，实测设备为 RTX 5070 Ti Laptop 12 GB、32 GB 内存。16 GB 待实机验证，27B 暂缓。具体的显存预留、CPU 线程和功耗策略留给本机部署时调优。

Qwen Code Desktop → DustFlow（仅本机）→ llama.cpp。客户端和模型负责工具、思考和任务结束判断。DustFlow 原样转发请求和流式输出，管理启动、单槽排队、缓存复用和空闲卸载。默认示例使用 64K 上下文、Q8 KV、MTP 2 和高思考档。DustFlow 不改写提示词，不裁剪聊天记录。客户端仍可能在长会话中自行压缩。

**已部署用户**　双击 DustFlow.cmd 启动，打开 Qwen Code Desktop，选择 DustFlow Qwen4 35B · 高。双击 Stop.cmd 停止。用 `python dustflow.py status` 查看实际服务版本、模型、窗口和休眠状态。测试结果和取舍见 [开发记录](DEVELOPMENT.md)。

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

## 1.1 模型目录

示例假定项目在 `projects/DustFlow`，权重在与 `projects` 同级的 `model`。每款模型一个目录，同一模型的不同量化、分片和视觉投影文件放在一起。配置显式指定权重文件，避免误选同目录下的其他版本。升级时保留已有 local.json，若移动过模型，请更新 path 后运行 check。

~~~text
model/
  Qwen4-35B-A3B/
    Qwen4-35B-A3B-abliterated-UD-Q3_K_XL-00001-of-00002.gguf
    Qwen4-35B-A3B-abliterated-UD-Q3_K_XL-00002-of-00002.gguf
projects/
  DustFlow/
    local.json
    runtime/
~~~

## 启动

1. 本机使用 Windows、Python 3.12 和 [Windows CUDA b13171](https://github.com/ggml-org/llama.cpp/releases/tag/b13171)。将 llama-server 和配套动态库放在 runtime/ 下。在项目根目录执行一次 `python -m venv .venv` 和 `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`。启动器会使用此环境。
2. 将 example.json 复制为 local.json，保留需要的模型并修改 path 和 default。路径相对于配置文件所在目录，也可写绝对路径。分片模型只填第一片，所有分片放在同一目录。已存在 local.json 时直接编辑即可。
3. 执行以下命令。双击 DustFlow.cmd 在后台启动默认模型。serve 保留前台日志，供排查启动失败时使用。

~~~powershell
python dustflow.py list
python dustflow.py check
python dustflow.py serve
~~~

看到 DustFlow 1.1.0 ready 后即可使用。网关启动后收到的推理请求会等待后端就绪。用 Stop.cmd 或 `python dustflow.py stop` 通知当前 Windows 会话中配置端口对应的 1.x 实例退出，等待当前推理和待保存的快照完成。使用自定义配置启动时，停止也要指定相同的 `--config`。Ctrl+C 可中断服务，可能丢失待保存进度。

服务连续空闲 15 分钟后自动卸载模型，进程和本机地址保留。下次推理请求会触发重新加载，首段正文需要额外等待。客户端仍需发送对话历史。运行库需支持 `--sleep-idle-seconds` 和 `--slot-save-path`。连接启动器显示的地址，后端日志中的随机端口供内部使用。

## Qwen Code Desktop 配置

在 Desktop 0.29.10 上验证了 [本地配置示例](qwen.example.json) 中的模型条目。退出桌面端，在 `%USERPROFILE%\.qwen\settings.json` 合并示例中的字段，保留已有提供商和个人设置。将 `DUSTFLOW_LOCAL_KEY=local-only` 添加到同目录的 `.env`（本机占位值）。示例关闭自动记忆提取以减少额外推理，会停止自动提炼跨会话记忆，按需保留原设置。若已配置好，无需重复操作。

客户端的模型 ID、端口、上下文长度应与 local.json 一致。示例提供低、高、极高三档。输出上限为 8192 token。不要使用这个模型模板未通过验证的 medium。

## 前缀复用和 SSD 缓存

冷槽遇到符合条件的多段文本首轮时，DustFlow 从实际模板中定位第一段长文本，在其末端附近预填并丢弃一个生成 token，再发送完整请求。切工作区时，后端有机会从此处接着算。已恢复的快照、已有历史、图像和短输入跳过预填。收益取决于共享前缀，首次可能稍慢，恢复点会占用额外内存。可用 `python dustflow.py serve --prefix-checkpoint 0` 关闭。复用节省计算，输入仍然计入窗口。

纯文本正文合计至少 4096 字符时可使用加密 SSD 快照。首条用户消息为多段文本时，用全部分段计算标识，且有助手历史后才参与读写。普通字符串沿用前 2048 字符。多媒体、`store: false`、`cache_prompt: false` 跳过快照。用 `python dustflow.py serve --no-disk-cache` 可完全停用快照读写，已有文件保留。

回答后等待 3 秒空档，追问取消尚未开始的保存。若立即切到另一段可识别的聊天，网关会尝试在切换前导出。导出期间需要排队，之后加密及写盘可与推理重叠。进程内同一候选每分钟最多保存一次。最近三组对话优先用内存。切回更早的长对话、重启或休眠后，网关按模型、运行库、参数和首条用户消息选择候选，后端核对可复用的 token。实际命中取决于历史。

缓存位于 `%LOCALAPPDATA%\DustFlow\cache-v1`。快照使用 AES-256-GCM 加密，密钥由 Windows 当前用户的 DPAPI 保护。加密快照合计上限 4 GiB，优先淘汰最久未用的记录，启动及读写时清理超过 7 天未使用的记录。单次写入期间还需要中转空间。仅允许一个实例使用这个目录。

**隐私说明**　快照可能包含可还原的对话信息。llama.cpp 在导入导出时短暂使用明文 `stage\transfer.bin`，操作结束即删除。意外断电或强制终止可能留下临时文件，下次启动会清理。删除不等于安全擦除。要清空缓存，先退出 DustFlow 再删除上述 cache-v1 目录。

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

示例使用 [SC117 Qwen4-35B-A3B-abliterated UD-Q3_K_XL](https://huggingface.co/SC117/Qwen4-35B-A3B-abliterated-UD-GGUF/tree/4506910f25535c114bb2139213518677e6c1335e/UD-Q3_K_XL)。需要同时具备两个分片。第二片包含 Engram 表，不可省略。权重和运行库均不随源码分发。

| 分片 | SHA-256 |
| --- | --- |
| UD-Q3_K_XL 第一片 | 4abe69b9844d2e5ec4f1eb91af014cf32d789277d19cc67126c8b149ce5bc9e7 |
| UD-Q3_K_XL 第二片 | 419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4 |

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

