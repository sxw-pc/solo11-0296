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

## Control-plane state recovery

`python -B -m control_recovery restore fixtures/control-restore.json` reconstructs a namespace revision and resolves route-to-pool references. The `reconcile` command plans actions for synthetic ingress resources identified by both name and instance ID. See `tests/test_control_recovery.py` for examples.
