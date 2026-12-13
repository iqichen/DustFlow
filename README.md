# DustFlow

项目方向、开发约定和实测结果见 [开发记录](DEVELOPMENT.md)。

DustFlow 用独立的模型配置启动本地 llama.cpp 服务。多个 GGUF 模型可以放在同一份配置里，每次启动加载一个。服务只监听 127.0.0.1，提供 OpenAI 兼容的文本对话接口。客户端配置由用户管理。

## 启动

1. 本机使用 Windows、Python 3.12 和 [Windows CUDA b13171](https://github.com/ggml-org/llama.cpp/releases/tag/b13171)。将 llama-server 和配套动态库放在 runtime/ 下。在项目根目录执行一次 `python -m venv .venv` 和 `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`。启动器会使用此环境。
2. 将 example.json 复制为 local.json，保留需要的模型并修改 path 和 default。路径相对于配置文件所在目录，也可写绝对路径。分片模型只填第一片，所有分片放在同一目录。已存在 local.json 时直接编辑即可。
3. 执行以下命令。双击 DustFlow.cmd 等同于启动默认模型。

~~~powershell
python dustflow.py list
python dustflow.py check
python dustflow.py serve
~~~

等日志显示 model loaded。按 Ctrl+C 退出，之后可用 python dustflow.py serve 其他模型ID 切换。Stop.cmd 会强制停止本目录 runtime 下的全部 llama-server 进程，仅适合无请求时应急使用。它不会停止 PATH 中其他位置的服务。

服务连续空闲 15 分钟后自动卸载模型，进程和本机地址保留。下次推理请求会触发重新加载，首段正文需要额外等待。客户端仍需发送对话历史。运行库需支持 `--sleep-idle-seconds` 和 `--slot-save-path`。连接启动器显示的地址，后端日志中的随机端口供内部使用。

## SSD 会话缓存

长文本聊天通过本机网关流式转发。消息正文合计至少 4096 个字符、首条用户消息为文本时，回答结束并空闲 3 秒后尝试保存单槽状态。同一对话的连续追问会取消尚未开始的保存。如果在这 3 秒内直接切到另一段可识别的聊天，网关会在切换前尝试导出原对话，已有后台写入时跳过这次导出。导出状态时推理仍需排队，随后加密和写盘在后台完成，只有需要从磁盘恢复快照的请求才需等待共用临时文件释放。同一候选记录每分钟最多写一次。网关用最近三组不同的对话前缀估计内存缓存是否仍可用，短对话也计入，但不写盘。切回更早的长对话、进程重启或休眠后，网关根据模型文件、运行库、参数和首条用户消息的前缀选择候选，由后端核对可复用的 token。命中量取决于实际历史。没有缓存也可正常推理。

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

在服务空闲时另开终端运行。探针会使用唯一槽位并改变缓存。自定义端口时传 --port。

~~~powershell
python probe.py
python probe.py --cache-test
python probe.py --interleave-test --limit 32
.\.venv\Scripts\python.exe -m unittest
~~~

first_visible_s 从发送请求计到第一段正文，包含模型思考耗时。total_s 是整次流式请求耗时。timings 为后端返回的计时。缓存测试连续发送两条共享长前缀的合成请求，预期依次回答 GREEN 和 BLUE。短样本不能代表完整客户端任务或满窗口稳定性。单元测试不加载模型。

交替测试在上述两条请求后插入一条无关短请求（RED），再回到长前缀（BLACK）。比较 BLUE 与 BLACK 的 first_visible_s、cache_n（复用量）及 prompt_n（新增处理量）。建议从新启动的空闲服务开始。Q3 示例的提示缓存上限为 768 MiB，已验证可保留这组请求的长前缀。更长的会话或更多客户端仍可能触发淘汰。

