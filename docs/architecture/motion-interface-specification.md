# 快速验证版运动接口规范（ROS 2 Humble）

协议版本 **1**，2026-12-02。供 D 操作入口、C 运动保护和 A 设备执行并行实现使用。[#18](https://github.com/Boon-Zhu/slam/issues/18) 记录行为决议、实机证据及 I1–I5 验收范围。本规范给出对应的线协议，即双方实际交换的字段、类型和时序。字段和枚举以 [dogzilla_interfaces 消息](../../src/dogzilla_interfaces/msg)及[服务](../../src/dogzilla_interfaces/srv)为准。本版给出了具体的工程选型，正式节点和实机时限仍待联调验证。

## 1. 端点与发送责任

下表为单机狗的解析后名称。实现采用相对名称并在 launch 中配置统一命名空间。表内的消息和服务均属于 `dogzilla_interfaces`。C 只发布一次保护后命令，A 执行、D 展示和记录同一条消息。D 的 GUI、CLI 和 B 的地图服务都不能直接发布执行命令。

| ROS 名称 | 类型 | 发送方 → 接收方 | 触发与交付 |
| --- | --- | --- | --- |
| `/motion/capabilities` | `msg/MotionCapabilities` | A → C、D | 启动、能力/健康/绑定令牌变化与周期在线通告。可靠、transient local、深度 1。 |
| `/motion/status` | `msg/MotionStatus` | C → D | 启动、状态变化和周期刷新。可靠、transient local、深度 1。晚加入可见最后状态，须另核当前启动身份和新鲜度。 |
| `/motion/bind_control`、`/motion/bind_device` | `srv/BindMotionSession` | D → C、C → A | 显式接管或失联后的再绑定。两跳共用一个会话。 |
| `/motion/input_challenge`、`/motion/command_challenge` | `msg/MotionChallenge` | C → D、A → C | 各接收方周期发出 INPUT 或 COMMAND 挑战。最新值。 |
| `/motion/confirmation_challenge` | `msg/MotionChallenge` | C → D | 有待确认事件时刷新 CONFIRMATION 挑战。最新值。 |
| `/motion/input` | `msg/OperationInput` | D → C | 周期完整快照，含中性输入。最新值。 |
| `/motion/command` | `msg/MotionCommand` | C → A、D | TRANSLATE、TURN、TREAD 的新命令或有效刷新。最新值。 |
| `/motion/stop` | `msg/MotionCommand` | C → A、D | STOP_MOVEMENT、STOP_ALL。优先、可靠、volatile、深度 10。C 等匹配回执，有界重试同一 ID。 |
| `/motion/receipt` | `msg/MotionReceipt` | A → C、D | 逐阶段发布，可按命令 ID 重发最近结果。可靠、volatile、深度 32。 |
| `/motion/operator_event` | `srv/OperatorEvent` | D → C | 主动停止、后方过近提示确认或雷达降级授权。 |
| `/motion/radar_health` | `msg/RadarHealth` | A → C、D | 每轮判定及故障、恢复时发送。最新值。没有扫描也须按接收端超时判定。 |

“最新值”采用 keep last 1、best effort、volatile。服务使用 Humble 默认服务 QoS。深度是缓存容量。所有时限用应用层监视，停止在独立优先回调中处理，串口写入由唯一执行者串行仲裁。队列深度、可靠送达和服务返回均不能证明动作生效。原始扫描沿用 `/scan`（`sensor_msgs/msg/LaserScan`），A 提供机身到雷达的 TF，C 按真实角域、量程和扫描年龄判断。实机审计中的发布端支持 best effort 订阅。[设备数据说明](../development/device-motion-data-device.md)

## 2. 公用类型、单位和枚举

下表 `UUID` 均为 `unique_identifier_msgs/UUID`（16 字节），`nil` 为全零。新会话、启动、操作、动作段、命令、事件和挑战各自生成独立 UUID。各 `uint64 sequence` 从 1 递增，仅在同一发送者、会话和规定流中比较，耗尽前重新绑定。未知枚举、未支持版本、非法组合、非有限数值均拒绝。默认构造的全零消息不能授权运动。

| 类型 | 字段及类型 | 取值和语义 |
| --- | --- | --- |
| `MotionSession` | `version: uint16`，`session_id, owner_id: UUID` | 版本为 1。D 创建此次接管的会话和持权入口身份，身份绑定到 D 验证过的真实连接。两个入口即使同属一人也各有身份。 |
| 同上 | `operator_epoch, protection_epoch, device_epoch: UUID` | 分别为 D、C、A 每次进程启动生成的标识。会话匹配比较全部字段。未绑定时 C 仍公布自己的 protection_epoch，其余未知项为 nil。 |
| `MotionTarget` | `kind, representation: uint8`，`profile: string` | kind 为 NONE=0、TRANSLATE=1、TURN=2、TREAD=3、STOP_MOVEMENT=4、STOP_ALL=5。representation 为 NO_TARGET=0、NAMED=1、SI=2。profile 是区分大小写的能力键。 |
| 同上 | `vx_m_s, vy_m_s, wz_rad_s: float64` | 基于 `base_link`，前、左、逆时针为正。NAMED 三分量全零，由 profile 表意。SI 平移至少一个线速度非零且角速度为零，SI 转向只有角速度非零。SI 的 profile 为空。TREAD 使用 NAMED 和踏步档，速度为零。NONE 和两种停止均使用 NO_TARGET、空名称及零分量。 |
| `MotionChallenge` | `session: MotionSession`，`purpose: uint8`，`token: UUID`，`window_ns: uint64` | 用途分别为 INPUT=1、COMMAND=2、CONFIRMATION=3。接收方生成一次性 token 并保存本端单调发出时刻和窗口，0 窗口无效。不同用途不能互换。 |
| `MotionLease` | `token: UUID`，`remaining_ns: uint64` | 答复挑战时复制 token，报告采样时源操作尚可保证的剩余时间。零值仅适用于撤销、无运动或无需许可的停止。计算见 §5。 |
| `MotionAlert` | `code: string`，`alert_id: UUID`，`note: string` | code 是程序分支依据，alert_id 标识本次事件，note 为供人阅读的说明。一个条件持续存在时沿用同一个 ID。清除、再发生才换 ID。 |

**快速版档位字典。** `forward_low`、`backward_low` 对应 A 的 X +2、−4，均已采纳。`left_low`、`right_low` 对应 Y +2、−2，`forward_left_low` 对应 X +2 与 Y +2，`turn_left_low`、`turn_right_low` 对应 Turn +30、−30，`tread_low` 对应 MarkTime 10。后六项有现场样本，实际可执行性以当次能力表为准。D 也可表达 `forward_right_low`、`backward_left_low`、`backward_right_low` 等请求，C 对缺少依据的组合明确拒绝。任何命名档的数值映射只由 A 使用。SI v1 支持能力表中逐点列出的已标定目标，使用相同有限数值精确匹配。

## 3. 各通路字段字典

### A 公布能力

| 类型 | 字段及类型 | 使用规则 |
| --- | --- | --- |
| `MotionCapabilities` | `version: uint16`，`device_epoch, bind_token: UUID`，`revision: uint64` | bind_token 是当前一次绑定机会。revision 是该 A 启动内的能力表版本，从 1 起。执行条件、档位或转换集合变化时递增并通知 C。 |
| 同上 | `exclusive_control, recovery_required: bool`，`fault_level: uint8`，`reason, body_frame: string` | A 核实控制资源独占，并报告是否待恢复。fault_level 为 0 正常、1 感知故障、2 停全部、3 要求独立断电。3 只描述目标处置。body_frame 为 base_link。 |
| 同上 | `profiles: MotionProfile[]`，`transitions: MotionTransition[]` | 每版完整替换，两表使用同版键。未列的直接转换须从全停重新启动，且独立满足该动作从静止启动所需的保护与能力条件。 |
| `MotionProfile` | `target: MotionTarget`，`availability: uint8` | OBSERVED=1 有样本，ADOPTED=2 已采纳，READY=3 在当前条件下 A 可执行。只有 READY 可以接受非零动作，C 仍独立检查保护。 |
| 同上 | `conditions, evidence_ref: string`，`axis_mask: uint8`，`max_segment_ns: uint64` | 条件与证据供诊断，程序以 availability 判定。掩码为该档涉及的设备轴。最大连续动作时长按动作段累计，0 表示未配置，不能按无限时长放行。续包不能重开计时。 |
| `MotionTransition` | `previous, following: MotionTarget`，`clear_mask: uint8` | 已核实的有向转换与必须完整清除的旧轴。反向另列。字节写入结果见 AxisWrite。 |

### D 传递持续输入，C 给出执行命令

| 类型 | 字段及类型 | 使用规则 |
| --- | --- | --- |
| `OperationInput` | `session: MotionSession`，`sequence: uint64`，`operation_id: UUID` | 每次真实有效刷新用新序号。持续按住用同一操作 ID，释放/中性用 nil。CLI 每条限时命令新建操作。 |
| 同上 | `translation_valid, rotation_valid: bool`，`translation, rotation: MotionTarget` | 完整快照的两个独立槽位。有效时各自只能是 TRANSLATE 或 TURN，无效时填 NONE。任何有效平移优先，受阻或不可执行时不回退到同时按住的转向。 |
| 同上 | `observation_mode: uint8`，`observation_id: UUID`，`lease: MotionLease` | NEUTRAL=0、DIRECT_HUMAN=1、IMAGE_AGENT=2。依赖图像的操作须携带 D 已核实的帧 ID，其余填 nil。GUI/CLI 类型与观察方式分别判断。 |
| 同上 | `external_holds: MotionAlert[]` | D 当前认定的全部流程限制，例如 MAPPING_FAILED、SAVING、IMAGE_STALE，每项独立清除。新绑定首次中性快照也携带完整集合。 |
| `MotionCommand` | `session: MotionSession`，`sequence, capability_revision: uint64`，`command_id, operation_id, segment_id: UUID` | command 和 stop **共用一个序号空间**。一次真正新下发用新 command_id。segment_id 标识一次实际启动至结束，续期不变。operation_id 关联原输入，独立恢复停止可填 nil。 |
| 同上 | `target: MotionTarget`，`lease: MotionLease`，`reason: string` | C 发布唯一最终目标。非停止使用 A 的 COMMAND 挑战，期限受源输入限制。停止走 stop 端点，lease 填零。常见原因为 CLEAR、OBSTACLE、REAR_TOO_CLOSE、RELEASED 或链路超时。 |
| 同上 | `stop_through_sequence: uint64`，`stopped_command_id, stopped_segment_id: UUID`，`stopped_kind, successor_kind: uint8` | 停止命令携带自己的序号作为撤销界限，覆盖这个会话中该序号及以前的运动包。填写被停动作段及 C 在该段最后发出的命令 ID；回执以同一停止 ID、段和界限关联，容许最后一次运动刷新丢包。原归属不明时填 nil/NONE。STOP_MOVEMENT 显式声明后继 NONE 或 TREAD。普通命令这些字段全零。 |

### A 回报执行，C 发布保护状态

| 类型 | 字段及类型 | 使用规则 |
| --- | --- | --- |
| `MotionReceipt` | `session: MotionSession`，`event_id, command_id, operation_id, segment_id: UUID`，`command_sequence, capability_revision: uint64` | 原样关联命令。每个新阶段产生新事件 ID，重发结果沿用原事件 ID。A 因自身 watchdog 发停时生成独立 command_id，command_sequence 为 0，并标明 device_initiated。 |
| 同上 | `device_initiated: bool`，`stop_through_sequence: uint64`，`stopped_command_id, stopped_segment_id: UUID`，`stopped_kind, stop_scope: uint8` | 显示所清段、类型、范围和界限。A 自发停的界限记录最近接受的 C 序号，并退休会话。普通运动的 stop_scope 为 NONE。 |
| 同上 | `stage: uint8`，`writes: AxisWrite[]`，`begin_ns, end_ns: uint64`，`reason: string` | RECEIVED=1、ACCEPTED=2、CALL_RETURNED=3、WRITTEN=4、FAILED=5、UNKNOWN=6、REJECTED=7、DEVICE_ACK=8。时刻是该 A 启动内的单调纳秒，未知填 0。DEVICE_ACK 需与命令关联的设备协议证据。机械停稳另录现场观察。 |
| `AxisWrite` | `axis, outcome: uint8`，`expected_bytes: uint32`，`written_bytes: int32` | 轴值 X=1、Y=2、MARK_TIME=4、TURN=8，可按位并组成掩码。逐轴结果为 NOT_ATTEMPTED=0、COMPLETE=1、SHORT_WRITE=2、FAILED=3、UNKNOWN=4。实写数未知填 −1。COMPLETE 要求应写数大于 0 且实写数相等。已尝试项按实际顺序排列，未尝试的必需轴也要列出。 |
| `RadarHealth` | `device_epoch, fault_id: UUID`，`sequence: uint64`，`health: uint8`，`fault_class, reason: string` | A 对全周判断 UNKNOWN=0、HEALTHY=1、FAULT=2。每次故障有独立 fault_id，fault_class 供同类许可跨短暂恢复匹配。健康时 fault_id 为 nil。区分 NO_SCAN、STALE_SCAN、COVERAGE_INVALID、DRIVER_EXIT 等来源。 |
| 同上 | `has_scan: bool`，`scan_header: std_msgs/Header`，`valid_rays, zero_rays, nan_rays, other_invalid_rays: uint32`，`max_invalid_arc_rad: float32` | 复制被评估扫描的 ROS 时间戳和 frame。四类计数互斥，合计为实有射线数，角域端点以外未覆盖范围由原扫描几何计算。无样本时 has_scan=false、统计清零；消费方判未知。C 同时检查健康消息和扫描各自的新鲜度。 |
| `MotionStatus` | `session: MotionSession`，`bind_token: UUID`，`sequence: uint64`，`ready, recovery_required: bool`，`reason: string` | C 的状态快照，序号在当前 C 启动内递增。ready 表示控制链具备处理输入的条件，具体动作仍受 alerts 限制。D 展示时注明过期或交接中。 |
| 同上 | `operation_id, last_command_id, last_receipt_event_id: UUID`，`alerts: MotionAlert[]` | 当前有效操作、最新受保护命令、最新关联回执与全部生效限制。无对应值用 nil。D 依 ID 连接命令、回执与流程，不能仅取最近收到的无关回执。 |
| 同上 | `pending_rear_ack: UUID`，`hide_forward_key: bool`，`radar_permission_id: UUID`，`radar_fault_class: string`，`radar_permission_remaining_ns: uint64` | 待确认后方事件 ID，nil 表示无待确认弹窗。隐藏状态是显示要求，不会伪造物理松键。许可标识及剩余量由 C 发布，过期显示须考虑消息年龄。D 不依此自行放行。 |

### 服务请求与响应

| 服务 | 请求字段 | 响应字段与含义 |
| --- | --- | --- |
| `BindMotionSession` | `session: MotionSession`，`request_id, expected_bind_token: UUID` | `accepted: bool`，`request_id: UUID`，`reason: string`。接收方比较启动身份与当前绑定令牌并原子换新令牌。接受表示进入中性/恢复阶段。 |
| `OperatorEvent` | `session: MotionSession`，`event_id, requester_id, operation_id, alert_id, human_authorization_id: UUID`，`kind: uint8`，`lease: MotionLease` | `accepted: bool`，`event_id: UUID`，`reason: string`。STOP_OPERATION=1、ACK_REAR=2、CONFIRM_RADAR=3。响应只确认事件受理，停止结果另等 A 的回执。 |

STOP_OPERATION 可来自任一已连接入口，由 D 验证 requester_id，指定当前会话和要撤销的 operation_id，D 看到空闲时可传 nil 请求归零。C 仅在该会话仍空闲时执行该请求；期间已开始新操作则回 STALE_OPERATION。D 收到新的主动停止时重新取当前操作 ID。ACK_REAR 指定 pending_rear_ack。CONFIRM_RADAR 指定当前故障 ID，并关联 D 可审计的现场人员授权 ID；代交的 agent 也必须有这项授权。两种确认均须绑定当前控制上下文、使用当前 CONFIRMATION 挑战。确认可在用户已松键后提交，operation_id 可为 nil。未使用字段填 nil。按事件 ID 去重先于挑战消费，重试得到原结果且不延长许可。

## 4. 启动、停止与恢复

1. **绑定。** D 验证 GUI/CLI 入口并分配 owner_id。从 A 的能力和 C 的状态读取当前启动身份与令牌。旧控制权切换时先撤销输入、经 C/A 全停并满足该流程的停稳条件。D 申请 bind_control，C 串行调用 bind_device。两跳使用同一组 session 字段、各自的令牌和请求 ID。任一步超时按原 ID、原载荷查询式重试，成功结果须缓存；仅两跳均成功才向 D 回 accepted。部分成功期间禁止新运动。接收者更换启动身份须从头绑定。会话 UUID 与发布者身份绑定，UUID 本身不提供身份认证。
2. **就绪。** 新绑定先接受完整中性快照、检查能力版本和独占。首次接管/恢复须完成关联的全轴归零，必要时核对现场停稳。未满足任一条件，C 保持 ready=false。只允许新的真实操作启动。C 可在 ready=false 时发停止命令，停止不得因旧能力版、无动作许可或未知旧段而被挡住。
3. **运动。** 两类有效输入同时存在时选平移。C 检查档位、雷达、外部限制和实际源意图。合法刷新产生新 command_id/sequence，同段 segment_id 不变，A 只更新截止，不重启步态。切换新目标时显式结束旧段。TREAD 算有运动行为，须逐次满足踏步净空和持续时间。普通障碍解除可恢复仍有效操作。
4. **停止屏障。** C 发出停止后暂停新非零命令。A 优先安装 stop_through_sequence 界限，拒绝随后迟到的旧运动。STOP_ALL 依 X、Y、MARK_TIME、TURN 四轴归零。STOP_MOVEMENT 完整清除已知上一类的所有活动轴。若拟切入踏步，C 收到匹配 WRITTEN 后再下发独立 TREAD，A 每次写非零前复核截止和撤销状态。重复停止只回已有结果。跨平移/转向的停顿从 C **首次收到**当前会话、待确认停止 ID、作用域、段和覆盖轴均匹配的完整写入回执起算；经过踏步仍保留上一运动类型。原类型未知时用恢复屏障。
5. **撤销与超时。** 最后一个有效请求释放、GUI 失焦、CLI 到期/中止或入口失联，D 撤销旧操作并发 STOP_OPERATION 和中性快照。只释放一个输入槽且另一个仍有效时，D 发新的完整快照，C 结束已失效类型并按 §3 重新选择。C 收不到有效 D 输入则全停。A 收不到有效 C 命令则独立全停，主动停后报告并退休旧绑定。停止/撤销不套用运动序号丢弃规则，即使旧操作的刷新先到也要撤销该操作。已经退休的操作的迟到撤销不能误停新操作。通信恢复、人工主动停止、控制权切换均须释放并重新发起。接收端保存当前会话内去重和退休记录；缓存需要清退时先退休该绑定。停止结果未知时重试同一 ID 可取原结果；需要再次执行归零必须使用新的停止 ID。
6. **部分写入。** 任一规定轴短写、失败、调用已返回但写入数未知，均不能报 WRITTEN。A 中止后继非零写，尝试四轴全停，并为此次停止记录独立命令/结果。锁定期间 D 继续显示具体失败轴，C/A 拒绝包括踏步在内的新运动。恢复时重新核实 A 身份、独占与能力，执行新 STOP_ALL，关联未知项留空。旧类型或停顿时刻丢失时，还须独立观察停稳或满足经 I1 验证的恢复条件。旧回执无权解锁。

## 5. 时效、告警与用户可见结果

**期限计算。** 每跳接收方发挑战时记录本端单调时间 `t0`。源端取得挑战后核实当前输入或上游许可，填入保守剩余量 `r`。在接收端时钟域中，截止取 `min(t0 + window_ns, t0 + r, 接收方自身上限)`。计时精度/漂移误差预算须从可用余量扣除。接收时已到期则拒绝，执行中到期即停止。每个 token 限定会话、用途、唯一发送方，首次有效答复后消费，超时废弃；可容许多个未过期挑战并行，快照仍按序号去旧。D 对电脑 GUI/CLI 入口也需有同样可验证的新鲜度，例如入口收到 D 的一次挑战后读取当前按键，并返回该次挑战及剩余有效期。D 取源输入、CLI 原始硬截止、图像有效期的最早者，C 再取自身保护条件与上游剩余期限。A 从实际段开始单独限制连续时长。旧心跳、重复包、ROS 时间和跨机裸 monotonic 值均不能续期。

**后方过近。** 雷达正常，且有效测距表明后方进入踏步保护范围时，C 先发 STOP_ALL，再发布 REAR_TOO_CLOSE。令 pending_rear_ack 等于该事件 ID、hide_forward_key=true。D 弹出“距离后方障碍物太近，请确认”，CLI 返回同一原因。重复扫描使用同一事件。障碍先移开也保留待确认。ACK_REAR 只确认该事件。确认后若后方仍过近，继续限制踏步；只有确认已完成且新的检测允许所请求运动，才处理仍真实有效的按键。松开即结束。隐藏键的显示至少覆盖告警或待确认仍存在的期间。踏步净空未知用 TREAD_SPACE_UNKNOWN，达到实测时限用 TREAD_LIMIT，均全停并显示真实原因。

**雷达故障。** A 负责全周健康，C 只在稳定恢复且有有效扫描时恢复正常保护。转向要求 360° 净空及不同的禁止/恢复边界。雷达故障使平移/转向停止，原操作仅在踏步空间与时长仍有依据时可踏步。C 接受 CONFIRM_RADAR 后从本端接受时刻起对当前会话、持权人、fault_class 计时。确认本身不启动，必须释放并重新操作。短暂恢复或同类复发不重置、延长或撤销许可；复发先停旧移动并要求新操作。到期仍故障则重新限制。D 显示“雷达不可用，避障未生效”。ACK_REAR 与 CONFIRM_RADAR 只能解除各自限制。

**其他流程。** D 在 external_holds 中分别维护建图失败、保存中、依赖图像的 agent 图像失效。新增限制须立即触发停止，也要包含在后续快照中。C 对并发限制取并集。清除只接受同会话、更新且有效的完整快照，清除后须新操作。建图失败确认与保存结果归 B/D。一个已核实的新画面只允许 agent 发起一次限时动作，D 以拍摄时间界限验证它晚于上一步约定的停止边界。仅 A→D 错误报告通道失联且必要链路正常时，D 显示上报状态过期，快速版不因此停车。

| 程序使用的 reason/code | 消费方行为 |
| --- | --- |
| OK、CLEAR、RELEASED | 成功或正常释放。仍按命令 ID 区分受理与执行。 |
| BAD_REQUEST、VERSION_MISMATCH、SESSION_MISMATCH、NOT_OWNER、STALE_SEQUENCE、STALE_OPERATION、EXPIRED、ID_CONFLICT | 拒绝或丢弃，不续期。旧会话只审计；当前操作非法且旧动作可能持续时转全停。同 ID 异载荷记冲突。 |
| CAPABILITY_UNVERIFIED、CAPABILITY_CHANGED、REJECTED_UNEXECUTABLE | 显示具体档位和当前能力版本。核实前拒绝运动，不替换成邻近档。 |
| INPUT_TIMEOUT、COMMAND_TIMEOUT、CONTROL_LOST、RECOVERY_REQUIRED | 全停并按故障层恢复。停止失败或无回执时显示结果未知。 |
| OBSTACLE、REAR_TOO_CLOSE、TREAD_SPACE_UNKNOWN、TREAD_LIMIT、RADAR_FAULT | 分别应用正常障碍、后方提示、踏步限制或雷达降级流程。 |
| MAPPING_FAILED、SAVING、IMAGE_STALE、WRITE_FAILED、WRITE_UNKNOWN | 各自保持限制并报告来源。未知错误码可作为诊断显示，不能据此解除限制。 |

## 6. 对接示例与验收

以下为实现端应读取的配置项。ROS 整数参数采用有符号 64 位整数，配置加载时检查正值和单位，再转换为消息使用的无符号字段。距离使用有限的正浮点数。下表的数值须由模块联调给出。

| 归属 | 配置键、类型与单位 | 生效约束 |
| --- | --- | --- |
| D | `source_timeout_ms`、`cli_max_duration_ms`、`image_max_age_ms`，integer 毫秒 | 发出快照前取当前源证据、CLI 硬截止或画面剩余寿命的最早者。仅依赖图像的入口需要画面配置。 |
| C、A（各自配置） | `challenge_period_ms`、`challenge_window_ms`、`peer_timeout_ms`，integer 毫秒 | 各跳分别配置。窗口须能容纳一次往返，接收端另行监视距最近一次有效输入的时间。两者先到者终止授权。周期和窗口的比值应在 I2 包含调度抖动时验证。 |
| C | `type_change_pause_ms`、`radar_permission_ms`、`tread_max_duration_ms`，integer 毫秒 | 分别对应换类等待、雷达同类故障授权、连续踏步。许可到期与 watchdog 独立。踏步取 C 配置与 A 当前能力上限的较短者。 |
| C | `rear_stop_m`、`rear_resume_m`、`turn_stop_m`、`turn_resume_m`，double 米 | 距离从雷达测量基点至有效障碍，阈值含相应扫掠与停车余量。距离 ≤ stop 触发，恢复须在相应区域有效净空 ≥ resume，且 resume > stop。未知角域不能通过这项检查。后方提示另须用户确认。 |
| C | `scan_max_age_ms`、`radar_recovery_ms`、`recovery_settle_ms`、`clock_margin_ms`，integer 毫秒 | 扫描时间戳与 TF 对齐，健康报告匹配同一帧。稳定恢复需多帧覆盖恢复时间。未知原运动类型时，从匹配的全轴写入开始按 I1 核实的停稳条件计时。每跳期限扣除时钟误差预算。 |
| C | `translation_stop_m`、`tread_envelope_m`、`tread_drift_m`，double 米，`max_ray_gap_rad`，double 弧度 | 平移检查机身坐标中请求方向的前半周。踏步检查全周至雷达测量基点的距离，须大于机身与停车余量包络加实测最大踏步漂移。扫描间隔及首尾角域间隙须在已验证的覆盖上限内。 |

C 的独立入口为 `ros2 run dogzilla_motion_protection motion_protection --ros-args --params-file <现场参数文件>`。参数默认值为零，缺有效配置时状态为 `CONFIGURATION_REQUIRED`。节点采用扫描时刻的 `base_link` 水平雷达外参。隔离测试中的距离、停稳时间、净空和漂移参数只用于重现模拟场景。

**一次前进到后方过近。** 示例中的 O、S、K、E 分别表示有效 UUID，101–103 仅为协议序号示意。

| 次序 | 调用与关键字段 | 消费结果 |
| --- | --- | --- |
| 1 | D 发 input，operation_id=O，translation_valid=true，translation=(TRANSLATE,NAMED,forward_low)，rotation_valid=false，lease 回答 C 的挑战 | C 校验新鲜度、选档并检查净空。 |
| 2 | C 发 command，sequence=101，segment_id=S，operation_id=O，target=forward_low，lease 回答 A 的挑战 | A 接受已就绪的该档，D 显示同一命令。 |
| 3 | 前方阻挡且后方过近。C 发 stop，command_id=K，sequence=stop_through_sequence=102，stopped_segment_id=S，target.kind=STOP_ALL。status 携 pending_rear_ack=E | A 四轴清零。D 隐藏前进键并弹窗。匹配 WRITTEN 只说明主机写完。 |
| 4 | 后方移障，D 仍显示提示。用户确认后 D 发 ACK_REAR，alert_id=E，event_id 为新的 UUID | C 只消除此项待确认。若用户已松手则保持停止。如果仍按住、其他限制已清且新扫描放行，可在新 segment_id 下发 sequence=103。 |

**验证分工。** 先验证生成类型、非默认载荷、ROS 序列化和服务请求/响应。I1 核对停止覆盖轴、重复/迟到回执、转换和实际停稳。I2 分别断开操作端→D、D→C、C→A，覆盖跨机延迟、重放和重启。I3 待 A 独立断电路径和电源域核实后再验证。I4 检查正常障碍、后方过近提示、确认前移障、踏步限制及雷达许可。I5 单列图像、控制权、建图/保存。各模块分别记录实际覆盖。发布频率、挑战窗口、各层 watchdog、踏步时长、停车余量、雷达健康与保护阈值由测量配置；缺值时相关能力显示未就绪。

在已加载 Humble 的工作空间执行：

```bash
colcon build --packages-select dogzilla_interfaces
source install/setup.bash
ros2 interface show dogzilla_interfaces/msg/MotionCommand
ros2 interface show dogzilla_interfaces/srv/OperatorEvent
```
