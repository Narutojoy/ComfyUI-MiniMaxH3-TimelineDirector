# 移动导演台 V2：独立运行架构方案

状态：Phase A 快照基础设施已完成用户本机重启/重新配对验收；Phase B 直接提交/定向中断与 Phase C 服务端状态/分段进度首版已提交，均待本机执行验收。

目标：ComfyUI 主力电脑保持运行时，手机可在笔记本浏览器关闭后继续编辑 Director 状态、提交工作流、停止任务并查看队列与分段进度。笔记本和手机始终是平等客户端，服务端是状态与执行事实的权威来源。

## 1. 现状与源码结论

- `mobile_sync.py` 已有配对会话、状态 revision、WebSocket 广播、命令转发、execution_status 与 queue_status 缓存。
- 会话当前保存在进程内存；ComfyUI 重启会丢失配对。
- 手机状态目前只是 Director UI 的状态对象，不是完整 ComfyUI workflow/API prompt。
- `js/mobile_desktop.mjs` 是当前命令中继：通过 `app.queuePrompt(0, 1)` 运行、`Comfy.SaveWorkflow` 保存、`/interrupt` 停止，并每 1.5 秒轮询 `/queue`。
- Python 采样链已经通过 `_send_timeline_segment_progress()` 产生真实分段进度，但当前使用 `PromptServer.send_sync()` 广播给浏览器，再由桌面脚本转发手机。
- 配对使用持久化的 `m3tdMobileUuid`，而 Planner 执行进度使用 ComfyUI graph node `unique_id`。这是两个不同标识，V2 必须显式建立映射，不能混用。
- Planner 节点的 `timeline_data` 是隐藏 UI 编辑数据的节点输入；完整执行还依赖整张 API prompt 图中的其他节点、连接和参数。

## 2. V2 目标架构

```
手机浏览器 ───────┐
                  ├── ComfyUI 后端 / Director Mobile Service
笔记本浏览器 ─────┘       ├── 配对与权限
                          ├── Director 状态与 revision
                          ├── 完整 workflow/API prompt 快照
                          ├── 任务提交、停止与队列状态
                          └── 执行事件与分段进度广播
                                      │
                                      └── ComfyUI PromptQueue / 执行引擎
```

后端是唯一的任务状态与进度来源。浏览器只负责编辑、展示和可选的工作流结构编辑，不再充当手机命令的必要中继。

## 3. 核心数据模型

每个配对会话需要关联：

- `node_uuid`：Director 节点持久化身份，用于配对。
- `planner_node_id`：最近一次完整快照中 Planner 的 ComfyUI 节点 ID，用于将执行进度归属到对应会话。
- `director_state`：当前手机/桌面导演台编辑状态及 revision。
- `workflow_snapshot`：完整 ComfyUI API prompt 图，以及快照版本、来源、更新时间。
- `active_prompt_id`、`queue_status`、`execution_status`：任务运行事实。
- `snapshot_revision` 与 `director_revision` 分离，避免只改 Director 状态时误判整张工作流图已同步。

快照必须由 ComfyUI 前端在工作流图可用时生成并上传。不能只保存 Director 状态来伪造完整工作流。

## 4. 独立运行时的状态更新流程

1. 笔记本连接 Director 时，前端生成完整 API prompt 图，并上传到后端；后端校验大小、结构、节点 ID 和关联的 `node_uuid`。
2. 手机修改 Director 状态时，后端按 revision 做并发控制。
3. 服务端将 Director 状态安全地写入快照中对应 Planner 节点的 `inputs.timeline_data`，并同步必要的尺寸/时长输入（必须先确认 UI 状态与节点 widget 的映射规则）。
4. 手机点击运行时，服务端只允许使用已验证且 revision 一致的快照；将它提交给 ComfyUI 原生执行队列。
5. 执行队列和进度事件由后端直接广播给同一会话的所有 WebSocket 客户端。
6. 笔记本重新打开时，比较快照版本；如果浏览器图比服务端旧，提示恢复/更新，禁止静默覆盖。

## 5. 进度与队列

- 队列状态以 ComfyUI 后端队列为准，不再依赖桌面浏览器轮询 `/queue`。
- ComfyUI 执行生命周期（开始、节点执行、成功、失败、中断）由后端监听/挂接。
- 分段进度复用现有 Python `_send_timeline_segment_progress()` 的数据语义，但增加服务端会话路由：通过 `planner_node_id` 找到对应 `node_uuid`/session，直接更新 session.execution_status 并广播。
- 多个 Director 会话同时运行时，必须按 prompt_id 和 planner_node_id 隔离，不能把一个任务的分段进度广播给其他会话。
- WebSocket 重连后，ready 消息返回最新 revision、快照版本、队列和执行状态。

## 6. 保存语义

V2 将保存拆分为两个明确动作：

- **保存 Director/工作流快照**：服务端持久化最新完整 API prompt 图及 Director 状态，可从手机触发。
- **导出 ComfyUI 工作流文件**：由客户端提供 ComfyUI 原生工作流格式或下载 API prompt JSON。不能假设服务端调用浏览器的 `Comfy.SaveWorkflow` 与原生 UI 保存完全等价。

第一版 MVP 优先提供可靠的 API prompt 快照导出/恢复；原生 workflow JSON 的双向转换作为独立兼容任务验证。

## 7. 持久化与安全

- 配对 token 仅保存哈希；所有快照和状态端点必须要求会话授权。
- workflow 快照和任务命令必须限制体积、校验 JSON 结构、限制 prompt_id 和节点 ID 字段。
- 持久化目录放在插件独立数据目录，采用临时文件 + 原子替换；避免 ComfyUI 重启导致配对/快照消失。
- 默认不暴露额外公网端口；继续使用现有 ComfyUI 地址与 WireGuard/LAN 访问路径。
- 对同一会话采用单写者/乐观锁：双端并发修改必须明确冲突，不允许后到的旧快照覆盖新状态。

## 8. 分阶段实施与验收

### Phase A：快照基础设施（先做）
- 新增独立模块，不改桌面 Director 节点的现有编辑逻辑。
- 增加上传、读取、更新、导出 workflow snapshot 的授权端点。
- 为会话记录 node_uuid、planner_node_id、snapshot_revision。
- 增加快照大小、结构、revision 和节点归属校验。
- 验收：桌面配对后上传完整快照；关闭笔记本后手机仍能读取快照；ComfyUI 重启后快照仍存在。

### Phase B：后端独立运行
- 调研并针对当前支持的 ComfyUI 版本封装原生 PromptQueue 提交接口。
- 复用 ComfyUI 的 prompt validation、execution lifecycle 和队列语义；禁止直接绕过验证写入内部队列。
- 验收：笔记本关闭后，手机修改 Director 状态并提交任务；任务在主力电脑执行。

### Phase C：服务端进度与双端同步
- 将 execution lifecycle、queue 状态和现有分段进度直接路由到会话。
- 验收：两端同时在线时进度一致；关闭笔记本后手机仍收到进度；重连后恢复最新状态。

### Phase D：保存、恢复与冲突
- 明确原生 workflow JSON 与 API prompt snapshot 的转换边界。
- 实现导出/恢复、重启恢复、冲突提示和任务中修改保护。
- 验收：重启 ComfyUI 后可恢复工作流快照；旧客户端无法覆盖新版本。

## 9. MVP 验收场景

1. 笔记本打开工作流并与手机配对。
2. 笔记本将完整 API prompt 快照上传服务端。
3. 笔记本关机。
4. 手机修改第 3 段提示词并复制同组上一段图片/音频资产。
5. 手机提交启用的 3 个分段。
6. 手机持续看到后端队列、当前执行分段、完成/失败/中断状态。
7. 笔记本重新打开后，能识别服务端有更新，不会静默覆盖。

## 10. 明确不做的捷径

- 不把手机状态 JSON 当成完整工作流。
- 不把 `PromptServer.send_sync()` 当作手机进度的唯一通道。
- 不绕过 ComfyUI prompt validation。
- 不让笔记本浏览器继续作为运行/停止命令的必要中继。
- 不在未验证原生保存兼容性前宣称服务端快照等同于 Ctrl+S。
- 不修改 `stable/mobile-director-v1`、`feature/mobile-director-shell` 或 `release/mobile-director-v2-rc1`。

## 11. 已核对的 ComfyUI 核心版本

用户本机 `git rev-parse --short HEAD` 返回：`49b61c3c`。已读取该 commit 对应的官方 `Comfy-Org/ComfyUI` 源码，确认：

- `PromptServer` 在初始化时创建 `self.prompt_queue = execution.PromptQueue(self)`。
- 原生 `POST /prompt` 处理顺序包括 `trigger_on_prompt()`、节点替换、`execution.validate_prompt(prompt_id, prompt, partial_execution_targets)`、敏感 extra_data 拆分及任务入队。
- 通过验证后，核心队列项为 `(number, prompt_id, prompt, extra_data, outputs_to_execute, sensitive)`，再交给 `self.prompt_queue.put(...)`。
- `PromptQueue.put()` 会触发 `queue_updated()` 并通知执行线程。因此 V2 不应自行构造队列项直接写入 PromptQueue；Phase B 必须复用原生验证和入队路径，或抽取等价的核心调用封装。
- `PromptQueue.get_current_queue_volatile()` 可用于读取运行中与待执行任务；`interrupt_if_running(prompt_id)` 提供按 prompt_id 精确中断的原生入口。

本次源码核对只确认了后端队列契约，不代表 V2 已实现提交接口。完整 API prompt 快照仍需与 ComfyUI 前端生成结果严格对应；不得把普通 workflow JSON 或 Director 状态对象误当成 API prompt。
## 12. Phase A 首版实现记录（待本机验收）

- 新增 `mobile_snapshot.py`：Bearer 会话授权的快照 GET/PUT 接口；按 `node_uuid` 保存到 `folder_paths.get_user_directory()/m3td_mobile_director/snapshots/`，采用临时文件 + `os.replace()` 原子写入。
- 同时保存 ComfyUI 序列化 `workflow` 与 API 执行图 `output`，独立维护 `snapshot_revision`，并发版本冲突返回 HTTP 409。
- 服务端验证配对 UUID 在 workflow 中唯一，并检查相同节点 ID 存在于 API prompt；兼容 `MiniMaxH3TimelinePlanner` 与 `MiniMaxH3TimelineDirector` 两种节点。
- 桌面端调用 `app.graphToPrompt()`；配对时采集、手机状态同步到桌面后刷新、手机发起运行前再次刷新。桌面模块导入 URL 已升级缓存版本。
- 已核对 ComfyUI commit `49b61c3c` 的 requirements 固定 `comfyui-frontend-package==1.57.6`，对应前端 tag 提供 `app.graphToPrompt()`，返回 `{ workflow, output }`。

边界与待验收项：

- 目前只是快照采集与持久化；运行仍走现有桌面浏览器中继，尚未实现手机独立提交任务。
- 快照文件可跨 ComfyUI 重启和插件更新保留，但配对 session/token 仍在内存中；重启后需要重新配对才能访问快照。
- 尚未在用户本机实测，需先确认序列化后的 UUID、节点 ID 与 API prompt 映射正确，再进入 Phase B。
- 多个 Director 节点场景下，快照绑定 UUID 对应的具体节点，不假定整张图只有一个 Planner。

## 13. Phase B 首版实现记录（已提交，待本机验收）

- 新增 `mobile_execution.py`，注册 Bearer 会话授权的 `POST /minimax_h3_timeline/mobile/run` 与 `POST /minimax_h3_timeline/mobile/interrupt`。
- 运行端点从持久化快照读取完整 API prompt 图，校验 node_uuid、执行节点类型及 snapshot_revision；在内存副本中用会话当前 Director state 更新 Planner 的 `inputs.timeline_data`，并同步 `generation_seconds`，不改写持久化快照。
- 运行提交复用本机已核对的 ComfyUI 原生处理关键路径：`trigger_on_prompt()`、`node_replace_manager.apply_replacements()`、`execution.validate_prompt()`，验证成功后按原生六字段队列项交给 `prompt_queue.put()`。
- 对 Director state revision 做提交前与验证后的双重检查；run request 使用 request_id 幂等映射，避免网络重试重复入队。
- 中断端点只允许操作当前配对 session 自己提交的 prompt_id；运行任务使用 `interrupt_if_running(prompt_id)` 精确中断，待执行任务则按 prompt_id 从队列移除，不调用全局无目标中断。
- 手机端运行/停止按钮已改为直接调用服务端 HTTP 端点；WebSocket 继续用于编辑状态同步和服务端事件广播。电脑网页不再是运行/停止的必要中继。手机端保存原生 ComfyUI 工作流仍需要桌面端，后续按保存语义单独处理。
- 以上是首版代码审查结论，不等于实机运行通过。尚未在用户本机加载插件或提交实际 H3 任务；必须先用小型/可控工作流验证 prompt validation、入队、任务归属和定向停止。
- 新增服务端状态查询端点，按 session 自己提交的 prompt_id 对照原生运行队列与历史记录，恢复 queued/running/completed/failed/interrupted 状态；手机端每 1.5 秒直接轮询服务端队列和执行状态，不依赖桌面网页轮询。
- H3 分段进度由 Python 采样线程直接调度到 ComfyUI 服务端事件循环，再按 `planner_node_id` 与 `node_uuid` 双重匹配会话并广播；手机直接接收原始段号、启用段序号及分段完成状态。
- 执行图中的 `timeline_data` 仅在本次运行的内存副本加入配对 UUID 元数据，Planner 将其传入有限分段计划，避免不同工作流中相同 Planner 节点 ID 串线；持久化快照本身不被修改。
- 仍未在用户本机实测，且当前进度粒度为 H3 分段级；节点级采样百分比/更完整生命周期事件仍需后续验证和完善。

## 14. Phase C 首版实现记录（已提交，待本机验收）

- 新增 `GET /minimax_h3_timeline/mobile/status`：从 ComfyUI 原生运行队列和历史记录识别本 session 的任务，返回队列、运行、完成、失败和中断状态；状态变化通过同一 session WebSocket 广播给手机和桌面端。
- 手机端在已配对状态下每 1.5 秒直接查询服务端状态，作为断线重连和桌面浏览器离线时的状态恢复路径。
- H3 Python 分段进度在采样线程中通过 ComfyUI 主事件循环调度到对应移动会话；通过 Planner 节点 ID 与配对 UUID 双重匹配，避免不同工作流中相同 graph node ID 造成串线。
- 手机独立运行时，服务端仅在本次执行图的内存副本中注入配对 UUID；Planner 将 UUID 写入 expanded finite plan，分段进度事件携带此身份。持久化 workflow/API prompt 快照不被注入字段污染。
- 进度粒度目前是 H3 分段级（当前原始段号、启用段序号、段完成状态）；节点级采样百分比和所有执行边界条件仍需实机验证。
- 本阶段代码均已提交，但没有本机 ComfyUI 运行环境可替代用户实机验收。不得将提交记录视为运行通过。
