# 入口流式连接排水与续接裁决台

面向入口平台值班与应用协议维护者。它裁定入口监听群组交接时，某个客户端是否可以在另一代会话继续取回已经提交的应用结果，以及宽限到点后应重试还是标记结果未明。输入均为合成证据。运行只需要 Python 3.11+ 标准库与 SQLite。

```powershell
python -B -m ingress_drain --db demo.sqlite demo
python -B -m ingress_drain --db demo.sqlite audit
python -B -m unittest discover -s tests -v
```

在仓库根目录执行，`demo` 使用空库。每个收据是一个非空 JSON 数组。事件含 `kind`、`id`、正整数 `rev` 与 `body`。较高修订取代较低修订；`null` 是撤回。原字节重复导入返回原收据号，同一修订内容冲突回滚整批。收据截止号与整数业务时点独立。`--cutoff` 重读历史证据，`--seal` 固定当前截止及裁决。`audit` 从原字节重建 SQLite 投影和各历史裁决。

## 独立入口

| 命令 | 持久化对象 | 可核对结果 |
| --- | --- | --- |
| `session SESSION AT` | `session_agreement`, `checkpoint_attestation`, `resume_claim`, `restore_receipt`, `resume_activation` | 当前会话代、双边共同游标、续接准备、激活与代际履历 |
| `placement APP REGION PROTOCOL AT` | `listener_cohort`, `listener_event` | 可接新连接的监听群组及同优先级争议 |
| `capacity COHORT AT` | `capacity_profile`, `stream_occupancy`, `migration_footprint`, `fault_scenario`, `source_release` | 双资源容量账本、准备/激活承诺与单故障情景核对 |
| `handover PLAN AT` | 监听群组与观测、`handover_plan` | 核对源入口是否仍能排在途流及目标何时可接入 |
| `request REQUEST AT` | `stream_request`, `request_observation` | 原代请求的提交、送达、回滚与争议 |
| `disposition REQUEST PLAN AT --route ROUTE` | 上述实体与封存裁决 | 切换建议、继续源连接、续接取回、重试或结果未明 |

```powershell
python -B -m ingress_drain --db manual.sqlite ingest fixtures/negotiated.json
python -B -m ingress_drain --db manual.sqlite session stream-1 45
python -B -m ingress_drain --db manual.sqlite placement feed north event-v1 45
python -B -m ingress_drain --db manual.sqlite handover move-1 45
python -B -m ingress_drain --db manual.sqlite request request-1 45
python -B -m ingress_drain --db manual.sqlite disposition request-1 move-1 45 --route resume --seal
python -B -m ingress_drain --db manual.sqlite disposition request-1 move-1 45 --route drain
```

## 业务证据

监听群组与会话各有独立代际轴。群组按区域与协议给新连接放置，再按优先级及监听代选取。旧组 `fenced` 后停止接新连接，已有连接可在宽限内继续。新组须等到旧组有围栏证据且本组已就绪。对原组的宽限右边界取群组租期末与交接截止的较早者，该时点本身已无源权限。

客户端和应用分别证明同一会话代、同一群组、同一游标和摘要。使用最大双边一致游标，各自最新证明中的较早时间加上会话允许年龄决定过期点。单边领先保留共同游标，摘要争议、双方前进到更新游标或过期会取消未激活的旧准备。目标回执要精确匹配继续的游标与下一会话代。客户端激活才推进会话代，已激活证明按激活时点判定。输入只模拟协议主体出具的可信证明类别，摘要表示持久提交序列前缀。

原请求日志独立区分已提交、已送达、回滚和未知。联合裁决时，新组必须在激活时已获放行；续接游标须覆盖提交时点与提交游标，同游标须匹配摘要。原组业务回执必须发生在旧代仍有权限时。新组可按同一提交凭证确认送达，不能用它创造原请求的提交。已提交但无交付证明的请求在宽限结束时保留 `committed_delivery_unknown`，未知的变更请求保留 `commitment_unknown`。终局回滚或声明可重放的请求可在目标具备资格后重试。

`resume` 与 `drain` 都须同时得到会话协定和交接计划授权。样例在时点 45 已有游标 42 的恢复准备。`resume` 返回 `offer_resume`，`drain` 返回 `keep_source`。更正应用摘要后，续接建议挂起。拿到更正与后续激活后，第 2 会话代接续已提交的结果，第 2 代送达回执可最终完成原请求。CLI 只作裁决和证据封存。

## 容量承诺

`ready` 只说明目标监听器可接新连接，不说明空闲连接槽与恢复内存够接下旧入口。引入容量合同（任一类证据缺席即完全回到旧行为）：`capacity_profile` 声明某群组代的连接槽与恢复内存总量（更高修订即缩容）；`stream_occupancy` 记录群组成员流 `established`/`released` 的真实占用时间线；`migration_footprint` 按迁移声明准备内存、激活后槽位与内存，以及备用策略 `independent`/`shared`；`fault_scenario` 是获批单故障情景（至多两个），声明该故障会启动哪些迁移；`source_release` 是源连接真实释放证据。

每笔承诺绑定群组代、时间段与业务阶段，全部在查询时从证据重算。准备期目标只占 `prepare_memory`，不占连接槽、源连接也绝不提前释放；只有客户端真实激活且源释放证据齐备，才把目标占用改为 `active_slots`/`active_memory` 并释放源侧。连接槽与恢复内存同时核算，计划里不预扣源侧、也不把准备后的负载当作已切换。激活证据先到而释放证据缺席时进入 `source_release_pending`，两边占用都不动。

备用内存能否共享取决于声明的故障是否互斥，而不是给容量打折：两项各需 3 内存的恢复任务，在独立故障模型证明只在互斥单故障中启动时，可各留独立备用只承诺一项，也可在该证明下共享一份备用、承诺两项；可同时发生的迁移绝不能复用同一额度，否则记 `fault_model_disputed`。每笔已承诺负载都逐一在每个声明单故障情景中核实可兑现性。

准备获得容量后，新的并发接入或群组缩容仍可能改变余量。`placement` 出现这类修订时，`session` 的激活裁决由可激活改为等待一份仍可兑现的新承诺（`activation_capacity_pending`），旧证明不沿用到实际激活；已激活的迁移持有现存承诺，后来的新接入等待或改投，不能反向抢走其容量。超卖、占用时间线争议或故障模型争议会让该群组在 `placement` 中以 `capacity_overcommitted` 停止新接入；`disposition` 的 `resume` 路由据此返回 `await_capacity_commitment`，而 `drain` 只依赖源连接、不受目标容量门控。
