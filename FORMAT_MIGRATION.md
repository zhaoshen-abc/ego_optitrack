# Robotics Data Format Migration

Reference: https://bytedance.larkoffice.com/wiki/YtPnwgclqiyDBGk3IN3cHccHnie

Reviewed through the authenticated browser on 2026-12-01. The document was last
modified on 2026-11-30. This is an implementation audit, not an acceptance report.
No recorded sample or physical calibration has been validated.

## Delivery Contract

The standard HDF5 is an additional validation artifact, not a replacement for
original recordings. Deliver the original files, their format documentation,
one standard CSV per IMU, and one `episode_NNNN.hdf5` per continuous recording.
Preserve the existing session files for provenance and legacy replay.

## Required Changes For Ego Data

| Area | Current implementation | Target / migration constraint |
| --- | --- | --- |
| Export | ZIP of the original session (`app/sessions.py:export_session`) | Add a separate standard delivery exporter; retain original files. |
| Metadata | `ego-session-v1`, task/operator/subject/device fields | Populate applicable `meta_info` datasets, collector/geo information, task flags, processing provenance, joint schema, IMU rate and primary camera. Do not infer task success from QC success. |
| Images | Original and preview MJPEG AVI; JPEG offset index | Keep source videos. Standard `frame/<camera>` contains UTF-8 TOS URLs to undistorted frames, never image bytes. `video_link/<camera>` references the corresponding source video. Intrinsics must match delivered images. |
| Camera names | `cam0` through `cam3`, SDK descriptive names | Use physical-position names under the standard camera naming rule. Names must agree across all HDF5 groups; document stereo pairs. SDK enumeration is not automatically the required clockwise order. |
| Camera time | Device `ts_us` plus pause-compressed host-relative `t` | Use real frame-bound sensor timestamps mapped to a documented common absolute nanosecond clock. Record timestamp source, reference event and mapping accuracy. Never derive timestamps from frame rate or host receive time. |
| State alignment | Nearest neighbor to cam0; no per-sample gap rejection | Linear position interpolation and shortest-arc SLERP within declared valid intervals and maximum gaps; no extrapolation or interpolation across tracking loss. Head and hand timestamps equal the primary camera timestamps. |
| Head | JSON position in mm, quaternion xyzw, validity flag | `head_state/pos`: float64 (N,3), meters; `ori`: float64 (N,4), normalized xyzw. L3 requires a valid head pose over the entire primary-video timeline, not placeholder fills. |
| Hands | Separate pose/joint JSON; SDK order and first-bone wrist fallback | Both `hand_state/left` and `right` contain `pos` (N,J,3), `ori` (N,J,4), `valid` and `ori_valid` (N,J). Shared unique joint names contain one wrist; document fingertip coverage and point semantics. |
| Missing hands | `null`, bone-list presence treated as validity | Invalid position/orientation components are all NaN with corresponding bool masks. `ori_valid` implies `valid`; L3 wrist orientation validity equals wrist position validity. Unknown orientation must not be an identity quaternion. |
| World frame | SDK coordinates, head-relative derived output | A fixed episode W: meters, right-handed, Z up, ground at Z=0, X along the horizontal projection of the first-frame body-forward direction. Head local axes are forward/left/up; wrist axes point toward fingers and from palm toward back of hand. |
| Camera transforms | Saved SDK/settings/handeye files; QC uses current settings | Use recording-time snapshots. Deliver per-camera `camera_extrinsics/<camera>` (N_camera,4,4), camera to W; rigid non-primary cameras also have constant `cam2cam_extrinsic/<camera>` (4,4), camera to primary camera. Camera axes are OpenCV right/down/forward. |
| IMU | Separate accel/gyro JSONL rows, default device rate | Standard CSV has exactly seven prescribed columns and final calibrated timestamps; measurements remain unfiltered and include bias and gravity. HDF5 `imu/data/<IMU_NAME>` is a scalar relative CSV path, not a measurement array. |
| IMU calibration | No standard bias/noise/time-calibration delivery | Provide actual bias and noise parameters with provenance and declared rigid IMU-to-camera transforms. Unknown values cannot be represented by invented zeros or identity transforms. |
| Instructions | Task reference/name, no standard clip datasets | Provide Chinese/English task descriptions and int64 half-open task intervals. L2 additionally requires per-primary-frame Chinese subtasks and action intervals with [-1,-1] padding. |
| Pause | Multiple recording segments collapsed into one relative timeline | Preserve segment boundaries and real timestamp gaps. Split into continuous episodes, or resolve the acceptance rule explicitly; never hide pauses by regenerating sensor timestamps. |

## Hard Blockers To Strict Export

1. Determine the SDK timestamp unit, sensor reference event, original clock
   domains and calibrated mappings for camera, mocap and IMU. Multiplying
   `ts_us` by 1000 changes units only; it does not establish an absolute clock.
2. Establish mocap-to-W, head-marker-to-head, tracker-to-wrist and camera/IMU
   rigid transformations. Raw marker or tracker orientation is not necessarily
   the anatomical orientation required by the specification.
3. Confirm SDK hand point meanings, ordering, fingertip availability and
   per-point tracking validity. `bones[0]` cannot be assumed to be the wrist.
4. Determine whether accel and gyro are genuine synchronous samples. The
   specification explicitly forbids inventing paired samples by interpolating
   independent streams. An unmatched-stream delivery requires prior agreement.
5. Supply actual IMU bias/noise calibration, measured sampling rate and data
   covering the complete video interval. The current recording starts/stops all
   streams together and does not guarantee IMU boundary coverage.
6. Supply image undistortion configuration and an accessible TOS destination
   or verified uploaded-frame manifest. Local paths and fabricated TOS URLs
   do not satisfy strict delivery.
7. Supply missing collector/geo/task metadata and select the applicable data
   tier. The spec contains both wrist-only and fingertip requirements; confirm
   contracted hand coverage rather than silently selecting J=1.

## Suggested Implementation Boundary

Keep acquisition and legacy replay operational. Introduce a versioned delivery
configuration, capture its snapshot with each session, and add an offline
exporter plus a strict validator. The exporter should use original sensor
timestamps and recording snapshots, reject unsupported calibration/stream
conditions, and produce actionable errors instead of plausible placeholder
data. Test array shapes/dtypes, masks, quaternion normalization, clock mapping,
gap handling, transform direction, camera-name consistency, IMU pairing and
external-file references using synthetic fixtures, followed by a real calibrated
recording. ZIP generation alone is not a standard-format conversion.
