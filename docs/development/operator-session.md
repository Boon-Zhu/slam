# 现场操作入口

2026-12-02。D 仅监听本机回环地址。同一工作站上的浏览器和 CLI 各自连接、申请控制权，状态里可查看当前持权入口和本入口 UUID。通过已验证的 SSH 本地转发访问 Pi 时，两端使用相同端口。工作站及隧道的访问者属于同一受信任的现场环境。

## 本地模拟

在已加载 Humble 的工作空间构建、运行：

```bash
colcon build --packages-up-to dogzilla_operator
source install/setup.bash
ros2 run dogzilla_operator operator_session --simulate
```

打开 `http://127.0.0.1:8765/`。点「申请控制权」，等待控制链就绪，按住方向键平移，A/D 转向。只松开一个方向时其余有效输入保留，松开全部按键、窗口失焦或输入超时会撤销本次操作。可在「命令、逐轴回执及限制」查看模拟保护端选择及模拟设备结果。页面刷新后获得新入口身份。

在另一终端加载同一 overlay。每个独立 CLI 使用自己的连接文件。文件只保存连接凭证，`status` 提供可公开显示的入口身份。

```bash
ros2 run dogzilla_operator operatorctl --session /tmp/dogzilla-console connect
ros2 run dogzilla_operator operatorctl --session /tmp/dogzilla-console status
ros2 run dogzilla_operator operatorctl --session /tmp/dogzilla-console stop
ros2 run dogzilla_operator operatorctl --session /tmp/dogzilla-console claim
```

如已有持权人，`claim` 返回旧持权人、本次 `stop.command_id` 和 `HANDOFF_WAITING_FOR_SETTLE`。等待 `stop.written=true`，现场观察已停稳后执行 `settled 本次命令UUID`，或点浏览器对应按钮。模拟模式下可为测试显式提供停稳确认。交接后用以下命令检查限时动作和结束回执：

```bash
ros2 run dogzilla_operator operatorctl --session /tmp/dogzilla-console move --translation forward_low --duration-ms 350
ros2 run dogzilla_operator operatorctl --session /tmp/dogzilla-console status
ros2 run dogzilla_operator operatorctl --session /tmp/dogzilla-console disconnect
```

每次调用输出一条 JSON。`operation_id` 对应源操作，`command`、`receipt` 保留 C/A 实际发送的身份与序号；运行中的命令与回执可能处于不同阶段。`stop.written` 要求本次命令、会话、段、界限与四个完整逐轴结果全部匹配。机械停稳由独立的 `settled` 记录。模拟状态标记为 `SIMULATED`。

## ROS 入口

省略 `--simulate` 连接正式 C/A。运行方显式提供 `--input-window-ms`、`--source-timeout-ms`、`--timing-margin-ms`、`--status-timeout-ms`、`--service-retry-ms` 和 `--cli-max-duration-ms`。模拟器内置时限仅供软件测试，真机取值由 #18 I1/I2 实测确定。节点名为 `operator_session`，支持 `--ros-args -r __ns:=/...`。ROS 端点、QoS、档位及确认规则见[运动接口规范](../architecture/motion-interface-specification.md)。

D 针对每一份入口输入发出一次性挑战。浏览器回答当时的完整两槽输入，CLI 另带原始硬截止。D 根据自身单调时钟核算有效期，对 C 的 INPUT 挑战传递更短的剩余期限。三方会话包含 D/C/A 启动身份。ROS 状态过期、会话已更换或绑定被拒后，重新申请控制权并从中性输入开始。A 单独上报失联时展示 `A_REPORT_STALE`；正式运动就绪仍取决于 C 的保护状态。后方告警通过 `ack_rear 事件UUID`，雷达降级通过 `confirm_radar 故障UUID 现场授权UUID`。可从状态中的 `service_result` 核查最近一次服务受理结果，执行结果查命令及回执。

C 对每次有效 STOP_OPERATION 生成唯一 STOP_ALL 命令 ID。按 RFC 4122 URL 命名空间对 UTF-8 字符串 `urn:dogzilla:operator-stop:` 加事件 UUID 的小写标准连字符表示计算 UUIDv5。同一事件重试复用同一结果。共享向量的事件为 `00000000-0000-4000-8000-000000000001`，命令为 `7e3d7c8d-8e87-5cba-9da8-b427e9bd5b2b`。

## 正式 D、C、模拟设备联调

在本机 Humble 工作空间，可用独立 ROS 命名空间启动已安装的三个模块。A 使用 mock 写入端，测试夹具提供合成 LaserScan、与其时间戳匹配的 RadarHealth，以及可在扫描时间查询的静态 TF。各时间和净空参数仅用于本机软件测试。

```bash
colcon build --packages-up-to dogzilla_operator dogzilla_motion_protection dogzilla_device_motion
source install/setup.bash
python3 src/dogzilla_operator/test/motion_chain_fixture.py
```

浏览器访问终端打印的 D 回环地址后申请控制权，CLI 使用同一地址作为 `operatorctl --url` 的值。夹具终端输入 `rear` 可在持续按住前进键时注入后方过近，观察全停、前进键高亮消失和待确认提示。`clear` 恢复模拟净空，`front` 在前方放置近障，`quit` 结束三个子进程。

```bash
colcon test --packages-select dogzilla_operator --return-code-on-test-failure
colcon test-result --verbose
```

测试从 D 的 HTTP 和已安装的 CLI 发起操作，分别切断源输入刷新、D→C 输入或 C→A 运动及停止通道。各跳按各自的较短期限停车，A 主动停车的四轴回执在 D 的 `device_stop` 中按会话和操作关联。独立断开仅通往 D 的设备能力及故障级别上报时，D 把 `A_REPORT_STALE` 和会话身份写入 ROS 日志，浏览器提示「设备错误上报已过期」。运动与执行端的保护链路继续运行。独立的机身运动、停稳和真机时限按 I1、I2 取证。

## 电脑接收俯视 RTMP 并按帧操作

在接收视频的电脑上运行 D，使解码、输入截止和停止回执接收使用同一单调时钟。正式模式的 D 需能在 ROS 图中访问 C/A。接收电脑安装 FFmpeg，并以 `--rtmp-listen rtmp://电脑本地地址:端口/live/overhead` 启动监听，相机向该地址发布。一次只连接一个可信现场视频源。端到端回环测试可在电脑上用 FFmpeg 合成画面，命令见 `test_observation_rtmp.py`。

真实 CLI 运动需显式提供 `--cli-max-duration-ms`。图像模式另需 `--capture-delay-ms` 与 `--image-max-age-ms`。前者是现场已核实的拍摄到 D 完整取得该帧的**最坏延迟上界**，要覆盖相机缓存、传输、连接初期积压、解码和本机调度。相对媒体时间戳、文件修改时间或一次平均延迟都不足以设定上界。后者是允许依据该图动作的最长年龄。缺少可核实的上界时保持图像模式未就绪。以下示例中的数值只用于本机合成视频和模拟 C/A。

```bash
ros2 run dogzilla_operator operator_session --simulate \
  --rtmp-listen rtmp://127.0.0.1:1935/live/overhead \
  --capture-delay-ms 100 --image-max-age-ms 10000 --cli-max-duration-ms 500
# 第二个终端提供测试画面
ffmpeg -re -f lavfi -i testsrc2=size=320x240:rate=10 -an -c:v flv -g 1 \
  -f flv rtmp://127.0.0.1:1935/live/overhead
```

在第三个终端建立依赖图像的 CLI 连接。先取得控制权，再取一张 JPEG。打开输出文件核对实际画面，读取同一次命令结果的 `observation_id`。每次观察选择新的文件名，避免覆盖此前证据。

```bash
ros2 run dogzilla_operator operatorctl --session /tmp/dogzilla-image connect --observation-mode image
ros2 run dogzilla_operator operatorctl --session /tmp/dogzilla-image claim
ros2 run dogzilla_operator operatorctl --session /tmp/dogzilla-image observe --output first.jpg
ros2 run dogzilla_operator operatorctl --session /tmp/dogzilla-image move \
  --observation-id "$FRAME_ID" --translation forward_low --duration-ms 100
ros2 run dogzilla_operator operatorctl --session /tmp/dogzilla-image observe --output after-stop.jpg
```

`observe` 返回文件绝对路径、帧 ID、拍摄时间下界、解码时刻和到期时刻。动作期间允许同一帧、同一操作、同一方向的短租约刷新。截止取原始动作时长、源新鲜度和该帧剩余寿命中的最短者。重复读取同一张已解码的图会得到原帧 ID。动作结束后，D 按本次匹配的四轴 WRITTEN 回执首次到达 D 的时刻建立停止边界。只有拍摄下界严格晚于它的帧可用于下一次动作。现场机械停稳仍需独立观察。

断流或帧过期会撤销操作、请求全停并上报 `IMAGE_STALE`。解码器重连后，重新运行 `observe` 并明确发起下一次 `move`。若 C/A 重启导致图像会话重绑，先在新绑定上显式 `stop` 并取得匹配回执。配置缺失、回执待核或尚未取得停后画面时，仍可查询状态和请求停止。直接观察人员可使用自己的浏览器或 CLI 走正常全停交接。

雷达降级由直接观察的持权人确认。图像 CLI 不具备代交授权能力。现场浏览器明确确认或人员运行 `confirm_radar 故障UUID 现场授权UUID` 时，D 为当前绑定、当前故障签发限时一次性确认请求，核对后记录持权人、会话、故障、授权和事件 ID。`last_radar_authorization` 与 D 日志用于查询提交证据。C 的受理结果、许可剩余时间由原状态字段报告。
