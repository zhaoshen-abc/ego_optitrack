# Ego 手部操作数据采集系统

面向第一人称（Ego）手部操作数据采集的软件 Pipeline：头环四目 RGB + LuMo 手部动捕同步录制，自动完成时间对齐、空间对齐、质量检查、回放与导出，支撑约 1000 小时规模的数据采集。

## 快速开始

1. 关闭 EGOViewer（否则相机被独占）。
2. 双击 `启动.bat`，浏览器自动打开 <http://127.0.0.1:8899/>。
3. 在「设置」页绑定头环 / 左手 / 右手刚体，并填写相机内参与头环 → 相机外参。
4. 在「任务」页新建任务并审批通过。
5. 回到「采集」页选择任务、填写人员与受试者，确认「采集检查」全部正常后开始录制。

命令行启动：

```bash
python -m app.server
```

端口：HTTP `8899`（占用时自动顺延 8900–8902），WebSocket `8765`（顺延 8766–8767）。

## 页面

| 页面 | 内容 |
| --- | --- |
| 采集 | 任务 / 人员 / 受试者 / 设备；四目实时预览；120Hz 位姿流驱动的头手刚体 3D 预览（坐标轴、轨迹、实测频率、实时坐标，按显示器刷新率绘制，可拖动旋转与缩放）；录制计时与任务进度；采集检查（手部出镜、Marker、位姿数据、头环视频、时间同步）；实时告警；开始 / 暂停 / 继续 / 结束 |
| 任务 | 新建任务（动作要求、单次时长、目标总时长、场景、出镜与遮挡要求、注意事项）、审批、状态流转、进度统计 |
| 数据 | 按任务 / 人员 / 日期 / 设备 / 质检 / 复核筛选；四目回放与时间轴；质检明细；标记有效 / 无效 / 需重采；导出 Session |
| 设置 | 设备状态、刚体绑定、默认人员与设备、相机内参与外参标定 |

## 目录结构

```
ego-capture/
  app/
    server.py        HTTP + REST + WebSocket 入口
    sensors/
      mocap.py       LuMo SDK 动捕源（120Hz）
      camera.py      Orbbec EGO-4B 四目相机源（30fps）
    recorder.py      录制器：Session 目录、AVI、暂停/结束
    analysis.py      时间对齐 / 姿态提取 / 空间对齐 / 质量检查
    sessions.py      数据查询、回放取帧、复核、导出
    tasks.py         采集任务与审批
    avi.py           MJPEG AVI 写入器（标准库实现）
    hub.py           WebSocket 广播与命令分发
    state.py         运行期共享状态
    util.py          日志与 JSON 读写
    config.py        端口、硬件参数、可持久化设置
  web/               前端（原生 HTML/CSS/JS，无构建步骤）
  data/
    tasks.json       任务库
    settings.json    设备与标定设置
    sessions/        采集 Session
    exports/         导出 zip
    logs/            服务日志
  启动.bat
  requirements.txt
```

## Session 数据格式

新版录制结束后自动排队执行后台质检与交付后处理，可继续录制下一条。
请先 `pip install -r requirements.txt` 安装后处理依赖。
HDF5、IMU CSV、图片及视频裁切结果保存在 `data/exports/deliveries/`，
不替代原始 Session；状态记录在 Session 的 `processing.json`。
完整配置、CLI/API、插值裁切边界与待核验事项见 [POSTPROCESSING.md](POSTPROCESSING.md)。

```
session_000001/
  metadata.json                 任务、人员、设备、时间、帧数、质检与复核状态
  rgb/
    cam0.avi ~ cam3.avi         原分辨率 MJPEG AVI（默认 1920×1200，30fps）
    cam0.preview.avi           480 宽预览副本（四路均有）
    cam0.idx.json               帧索引（JPEG 偏移 + 时间戳）
    frame_timestamps.json       四路逐帧时间戳
  mocap/frames.jsonl            120Hz 原始刚体数据（离线重对齐的唯一真源）
  mocap/imu.jsonl               原始 accel/gyro 独立样本
  hand_gt/left_hand_pose.json   30fps 左手姿态（mm / 四元数）
  hand_gt/right_hand_pose.json
  hand_gt/left_hand_joints.json ~ right_hand_joints.json  原始关节布局的派生结果
  head_pose/head_pose.json      30fps 头环位姿
  calibration/camera_intrinsic.json
  calibration/extrinsic_transform.json
  alignment/sync_result.json    时间同步误差与逐路对齐结果
  alignment/spatial_alignment.json  手部相对头环的位姿
  quality/quality_report.json   质量检查项与总体结论
```

`metadata.json` 主要字段：`session_id`、`task_id`、`task_name`、`operator_id`、`subject_id`、`device_id`、`start_time`、`end_time`、`duration`、`data_status`、`quality_status`、`frames`、`rigid_roles`，人工复核结果写入 `review`。

## 时间与空间对齐

- **时间对齐**：手部工装无同步脉冲，采用软件同步。动捕帧按设备时间戳校正到主机时钟，视频帧按接收时间落盘；`analysis.py` 在统一时间轴（以 cam0 的 30fps 为基准）上做最近邻配对，输出每路匹配帧数、均值 / P95 / 最大误差与是否对齐成功。
- **离线重对齐**：`mocap/frames.jsonl` 与 `rgb/frame_timestamps.json` 为原始真源，可直接重新运行 `analyze_session()` 生成新的对齐与质检结果。
- **空间对齐**：记录头环与手部在世界坐标系下的位姿，输出手部相对头环的位姿（头环坐标系，mm / 四元数）；结合相机内参与头环 → 相机外参，把相对位姿投影到 RGB 画面，用于「手部是否在画面内」判断。

## 关键实现

- **视频封装**：无 ffmpeg 依赖，逐帧 JPEG 直接写成标准 MJPEG AVI（VLC / 系统播放器可播），避免大规模采集产生海量小文件。
- **写盘策略**：动捕 JSONL 流式写入；视频每路独立写入，结束后回填 AVI 索引；暂停期间不写入数据。
- **回放**：服务端按时间戳在 AVI 索引中定位 JPEG，前端预解码为 ImageBitmap 后按时间轴绘制。
- **质检项**：RGB 完整性、头部位姿完整性、手部 GT 完整性、手部出镜率、Marker 丢失率、时间同步、有效时长；未绑定的刚体对应检查自动跳过。

## 存储估算

四目 480 宽 MJPEG 30fps 实测约 2.3 MB/s，折算约 8.3 GB/小时；动捕约 0.2 GB/小时。1000 小时原始数据约 **8.5 TB**，建议使用独立数据盘并把 `data/` 指向该磁盘。

## 配置

硬件 SDK 路径默认自动探测，也可用环境变量指定：

| 变量 | 含义 |
| --- | --- |
| `LUMO_SDK_DIR` | LuMoSDKPy 目录 |
| `LUMO_IP` / `LUMO_PORT` | 动捕 ZMQ 地址，默认 `127.0.0.1:6868` |
| `ORBBEC_BIN` | `OrbbecSDK.dll` 所在目录 |

## 已知限制

独立的三角铁图像头眼标定 refinement 工具见 [调用说明](docs/TRIANGLE_REFINEMENT.md)。
支持近似标定和交付数据输入，输出候选外参、时间 offset、质量报告及可选投影视频；
暂不接入录制、交付或自动激活流程。依赖安装使用 `requirements-refinement.txt`。

- 手部 GT 依赖 LuMo SDK 的刚体解算精度，当前按刚体位姿输出，未做手指关节级重建。
- 「手部在画面内」为基于头环位姿 + 相机内参/外参的近似判断，需完成标定后才可用于质检。
- 任务审批为软件内流程，未接入外部审批系统。
