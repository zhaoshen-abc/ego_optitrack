# Offline Delivery Pipeline

## Operating Model

Install `pip install -r requirements.txt` on the capture machine. Hardware
acquisition still uses the existing SDKs and standard-library recorder. NumPy,
h5py and OpenCV are imported by offline processing, not per sensor callback.

At recording start, save task, delivery configuration, QC thresholds and available
calibration snapshots. During recording, append original mocap/IMU JSONL rows and
MJPEG AVI frames; add only a segment number and original host timestamp. At stop,
flush files, finalize AVI indexes and enqueue a serial background job. Heavy QC,
alignment, CSV generation, image decoding/undistortion and HDF5 writing happen
afterwards. Another recording can start while processing is queued/running.

`processing.json` persists `queued`, `running`, `completed` or `failed`, the job
ID, stage, output directory, warnings and errors. Server startup retries jobs
left queued/running for a finalized recording. Failed jobs can be retried from
the Data page. Repeated requests for an active job return that job, not another
conversion. Deletion is blocked while that session has an active job.

The original export button still exports the original Session ZIP. The new
delivery button generates the converted directory. Original recordings and their
format documentation should be submitted alongside this additional artifact.

## Output

```
data/exports/deliveries/session_NNNNNN/<job_id>/
  processing_report.json
  source_metadata.json
  delivery_config.json
  FORMAT.md
  calibration/                 # calibration copies and SHA256 provenance
  episode_0000/
    episode_0000.hdf5
    imu/IMU_HEAD_0.csv
    rgb/CAMERA_*.avi            # lossless selected-frame MJPEG remux
    images/CAMERA_*/distorted/*.jpg
    images/CAMERA_*/undistorted/*.jpg
    images_manifest.json
    source_manifest.json
    validation_report.json
  episode_0001/                # additional supported continuous intervals
    ...
```

There is no frame-number-based timestamp generation. Per-camera frame indexes
in `provenance/source_frame_index` link the crop to original video and timestamps.
Delivered AVI frames and image arrays have the same selected order. JPEG payloads
are copied into the cropped AVI without re-encoding. The AVI nominal FPS is not
a substitute for the HDF5 hardware timestamps, including real dropped-frame gaps.

Build in a sibling staging directory, validate, then atomically publish. Existing
output directories are never overwritten. Exceptions remove the current staging
directory. A forcibly killed process may leave a `.staging-*` directory; it is
not a completed result and is not referenced as a successful job output.

## IMU Policy

CSV columns are exactly:

```
timestamp_ns,accel_x_mps2,accel_y_mps2,accel_z_mps2,gyro_x_radps,gyro_y_radps,gyro_z_radps
```

Default target timestamps are the original gyro sample timestamps. Linearly
interpolate accel (or gyro when using the accel target) only between finite valid
source endpoints. No extrapolation, no nominal-rate grid, no extra timestamps,
no boundary padding, and no interpolation across a pause, an invalid sample or
a gap larger than `max_imu_gap_ms`. Exact supported samples retain their values.
Bias and gravity are not subtracted; no filtering or smoothing is applied.

Crop to the valid support intersection. Each video episode lies within one
continuous supported IMU interval. CSV includes existing target-grid samples
immediately bracketing the selected image endpoints, but never extends past raw
valid overlap. Missing IMU produces a header-only CSV and `has_imu=False`, not
invented measurements. The reported rate is the observed retained CSV rate,
not a claimed configured sensor sample rate.

This interpolation policy is explicitly requested by the user and differs from
the Feishu rule prohibiting interpolated pairing of independent IMU streams.
Reports label the deviation. `strict_compliant=False` must not be read as a
successful strict acceptance result.

## State And Geometry

Mocap positions are converted from mm to meters. State is resampled onto each
camera's own hardware time axis using linear position interpolation and
shortest-arc quaternion SLERP. Invalid source endpoints, tracking loss, segment
boundaries, large gaps and out-of-range queries are not interpolated. Head-invalid
primary frames are removed, and discontinuities split episodes rather than being
filled. Hand position/orientation validity is per point; missing components are
all NaN. Unknown wrist orientation also invalidates that wrist position to
preserve the L3 wrist mask invariant.

Repeated hand arrays are reported, not automatically classified as tracking
loss: legitimate stationary poses can repeat. Missing legacy confidence cannot
be recovered. Future recordings preserve an explicitly available zero-confidence
field instead of dropping it. Verify SDK point semantics and source freshness
before claiming physical accuracy.

Recorded `LeftHand`/`RightHand` roots map to `wrist`; other names are lowercased.
Left/right layouts must match. The existing 22-point layout is retained, including
`PinkyLittle`. Default links follow numbered finger chains, with no guessed link
for `PinkyLittle`. Supply `joint_names` and `joint_links` to declare verified
semantics/topology; `joint_links: []` produces an int64 `(0,2)` dataset.

Transform configuration (all translations in meters):

- `world_from_mocap`: T_W_mocap, the fixed standard world from SDK world.
- `head_from_anatomical`: T_tracker_head, anatomical head to head-ring tracker.
- `wrist_from_anatomical.left/right`: T_tracker_wrist for each wrist root.

The convention is `T_W_anatomical = T_W_mocap @ T_mocap_tracker @ T_tracker_anatomical`.
Camera world transforms use the original head-ring pose, not the anatomical-head
pose. SDK source-to-cam0 extrinsics are converted from mm to meters, then chained
with the recorded `T_head_cam0`. Relative camera and IMU-camera transforms are
generated only from actual available calibration. No fabricated identity
calibration is used for missing device pairs.

If world/anatomical calibration is absent, output remains an explicitly labeled
local candidate in the original mocap frame (meters). It does NOT automatically
claim Z-up, floor height, initial body-forward direction or anatomical axes.
An invalid explicit head binding is not replaced by the most-tracked object;
only a unique recorded head name can serve as a warned fallback.

## Configuration

See `examples/delivery.json`. For future sessions set `settings.json`'s `delivery`
object; it is copied into `calibration/delivery_config.json` at start. Existing
sessions can be processed with a separate CLI config or POST request config.

Important options:

- `enabled`: automatic delivery generation; false still performs background QC.
- `max_state_gap_ms`: default 50, maximum bracket interval for state interpolation.
- `max_imu_gap_ms`: default 20, maximum bracket interval for IMU interpolation.
- `max_video_gap_ms`: default 200, split primary episodes at larger gaps.
- `imu_target`: `gyro` or `accel`, always an existing source timestamp grid.
- `head_rigid_id`: explicit verified binding; null uses recorded binding/name.
- `camera_names`: SDK index to standard physical camera name. Example order is
  provisional; verify clockwise numbering and stereo pairing on the device.
- `images`: default true; false produces a numeric/video diagnostic artifact
  without image URL datasets, and records that omission.
- `image_width`: null keeps native image size; example uses 480. Raw source and
  lossless videos retain original resolution. Rectified K matches resized output.
- `calibration_files`: optional explicit paths for `camera_calibration`,
  `camera_extrinsic`, `handeye`. Otherwise use recording-time local snapshots;
  never silently inherit current service calibration. Paths may be absolute or
  relative to the session; used files are copied with SHA256 provenance.
- `collector_info`, `geo_info`, `imu_calibration`: actual metadata/calibration
  dictionaries. Missing values are not invented from QC or default zeros.
- `task_success`: null is unknown/omitted, never inferred from QC pass.
- `strict`: reject unresolved warnings instead of publishing a candidate. With
  the requested interpolated-IMU policy, strict Feishu compliance is not claimed.

Clock mappings for `camera_clock`, `imu_clock` and `mocap_clock`:

```json
{"offset_ns": -27023953, "scale_ppm": 0}
```

`output_ns = anchor_ns + round((raw_us*1000-anchor_ns)*(1+scale_ppm/1e6)) + offset_ns`.
A nonzero `scale_ppm` requires a shared explicit integer `anchor_ns`; this avoids
epoch-sized float precision loss and inconsistent per-stream anchors. With no
mocap mapping, a recorded handeye offset uses `mapped_mocap = raw_mocap - offset`.
This is a candidate mapping that still requires calibration provenance. Never
globally reuse a legacy offset whose profile limits its applicable recordings.

Instruction config uses original PRIMARY-video 0-based half-open frame indexes:

```json
{"instructions": [{"cn": "拿起杯子", "en": "Pick up the cup", "start": 0, "end": 300,
  "actions": [{"cn": "伸手", "start": 0, "end": 90}]}]}
```

Clips and per-frame subtasks are remapped to each output episode. Without explicit
instructions, use the captured task name for Chinese; missing English is reported,
not silently machine-translated. Action intervals use `[-1,-1]` padding.

## Images And TOS

OpenCV processes recorded `kannala_brandt4` as an equidistant fisheye model. Output
undistorted K has equal fx/fy and principal point `((width-1)/2,(height-1)/2)`.
Original images keep the source JPEG bytes. Rectified images are JPEG-encoded.
Absent calibration leaves only original distorted images with a warning.

Local mode writes relative image references for development. Upload generated
images to TOS separately; then provide `image_url_manifest`, a JSON object whose
keys include the episode directory to avoid collisions across split episodes:

```json
{"episode_0000/images/CAMERA_HEAD_STEREO_FISHEYE_0/undistorted/000000.jpg":
 "tos://bucket/session_id/episode_0000/CAMERA_HEAD_STEREO_FISHEYE_0/000000.jpg"}
```

Regenerate using the manifest to write supplied URLs. This implementation does
not invent TOS URLs, upload with unknown credentials or claim remote accessibility.
Local validation does not certify physical calibration accuracy or remote URL
availability. All such limitations remain visible in the processing report.

## CLI And API

```sh
python -m app.delivery /path/to/session /path/to/new-output --config examples/delivery.json
python -m app.delivery /path/to/single_session.zip /path/to/new-output --no-images
python -m app.validation /path/to/output/episode_0000
python -m unittest discover -s tests -v
```

ZIP conversion accepts exactly one Session, extracts to a temporary directory
with path-traversal checks, converts, then removes that temporary source copy.
Large ZIPs require temporary disk space. The original ZIP is never changed.

`POST /api/sessions/<sid>/delivery` queues a job; optional body is
`{"config": {...}}`. `GET` returns persistent status. `POST .../realign` also
queues the background pipeline. Completed output paths are local filesystem
paths, not remote download URLs.

## Original Recording Format

`metadata.json` describes task, people/device IDs, start/end host times, original
counts, SDK rigid names/bindings and pause segments. `rgb/camN.avi` contains source
MJPEG frames; `camN.idx.json` contains `data_offset` and `[offset,size]` entries.
The JPEG begins at `data_offset + offset + 8`. Previews are separate files.

`rgb/frame_timestamps.json` contains per-camera frame ID, device `ts_us`, legacy
pause-compressed relative `t`, and (new recordings) host time/segment. Do not
use `t` to replace original sensor timestamps. The source adapter calls SDK
`ob_frame_get_timestamp_us`; exact sensor reference event still needs SDK/device
documentation.

`mocap/frames.jsonl` stores original frame number, SDK timestamp, mapped host time,
relative `t`, rigid `p/q/track/markers`, hand skeletons and markers. Position is
SDK millimeters; quaternion is xyzw. Hand point confidence is optional, and
legacy absent confidence may mean zero or unsupported. SDK world axes and local
point axes are not automatically the standard W/anatomical frames.

`mocap/imu.jsonl` stores independent `kind=accel/gyro` samples with SDK timestamp,
host/relative time, index and x/y/z; units are m/s^2 and rad/s. These original
unpaired samples remain the provenance source even when a paired CSV is emitted.

Existing `hand_gt`, `head_pose`, `alignment`, `quality` JSON files support legacy
replay/QC and are not the standardized HDF5 schema. They are regenerated only by
the background legacy analysis. Standard conversion uses original mocap/video
timestamps and stored calibration, not those nearest-neighbor derived files.

## Automatic Background TOS Upload

Successful server-managed delivery conversion automatically queues all exported
files for TOS upload. Uploads run on a separate serial worker, so network latency
does not block capture or the next delivery conversion. Quality-only/failed
conversions do not upload; source recordings and manually exported raw ZIPs are
not included. Standalone `python -m app.delivery` conversion does not enqueue.

Default destination:

```text
tos://ego-motion-capture/ego_optitrack/deliveries/<episode_id>/<processing_job_id>/
```

Relative directories, including HDF5, images, calibration and reports, are
preserved. Each processing run has its own UUID, avoiding overwrites between
runs. Uploading does not rewrite local image references in HDF5 or make the
objects public; strict-format compliance remains a separate conversion concern.

Install `pip install -r requirements.txt` before restarting the server. TOS is
enabled by default. Copy `tos.local.example.json` to `tos.local.json` in the
repository root and fill in the AK/SK locally on each deployment machine.
`tos.local.json` is ignored by Git; never force-add it. No login password is
stored. `TOS_CONFIG_FILE` can select an alternative local JSON file outside the
repository. Environment variables override the local configuration and defaults:
`TOS_ENABLED` (`0` disables uploads), `TOS_ACCESS_KEY`,
`TOS_SECRET_KEY`, `TOS_BUCKET`, `TOS_REGION`, `TOS_ENDPOINT`, `TOS_PREFIX`.
Credentials are not returned by the settings API or upload status.

The episode detail page and delivery-status API expose `processing.upload`
with `state`, `files_done`, `files_total`, `uri` and redacted `error`. Refresh the
detail page to see current progress. Each delivery directory stores
`tos_upload.json` and `.tos_checkpoints/` locally; neither is uploaded. Multipart
uploads use checkpoints, two concurrent parts and bounded SDK/file retries.
Do not edit/delete a delivery directory while it is being uploaded.

On server restart, queued/running/failed uploads resume and completed files are
skipped. Fully published deliveries without upload state are also queued; partial
conversion staging directories are ignored. To retry without restarting:

```python
from app import tos_upload
tos_upload.enqueue("/absolute/path/to/data/exports/deliveries/episode_id/job_id")
```

The original files remain local even when uploading fails. Destination settings
are persisted per job, so resuming a job does not silently move it to a different
bucket/prefix after configuration changes.
# Unified Recording Layout

New live recordings use one directory locally and in TOS:

```text
data/episodes/<task>/episode_000001_YYYYMMDDTHHMMSS_<device>/
  episode_000001_YYYYMMDDTHHMMSS_<device>.hdf5
  rgb/CAMERA_HEAD_STEREO_FISHEYE_0.avi
  rgb/CAMERA_HEAD_STEREO_FISHEYE_1.avi
  rgb/CAMERA_HEAD_MONO_FISHEYE_3.avi
  rgb/CAMERA_HEAD_MONO_FISHEYE_2.avi
  imu/IMU_HEAD_0.csv
  images_manifest.json
  source_manifest.json
  validation_report.json
```

TOS mirrors this directory under `ego_optitrack/deliveries/<task>/<episode>/`.
There are nine payload files for four cameras. `metadata.json` is NOT a payload
file: metadata is embedded in `source_manifest.json`. Local page metadata, quality,
replay indexes and upload checkpoints live under `data/.episode_state/<task>/<episode>`
and are never uploaded. UUID stays inside the source manifest, not in an extra file
or directory layer. Episode counters persist across deletion.
Existing local exports and cloud objects are not automatically moved or deleted.

Live postprocessing retains every recorded camera frame and generates one HDF5.
`head_state/valid` marks supported poses; unsupported poses are NaN.
`provenance/imu_support_valid` marks paired IMU support on the primary video grid.
`provenance/missing_frames_before/<camera>` estimates internal camera gaps from
hardware timestamps; it does not synthesize images. Original independent IMU
measurements are temporary during conversion; the final CSV is an interpolated
paired view. After successful validation/publication, raw JSONL and temporary
capture files are removed. The AVI bytes are unchanged and renamed to standard
camera names. Failure before publication retains raw capture for retry. Successful
compaction is irreversible: raw conversion/realignment cannot be rerun afterwards;
the existing final payload can be re-uploaded. Historical raw episodes can still
be converted explicitly, but existing exports/cloud objects are not auto-migrated.
Hardware timestamps, not constant-rate AVI playback duration, define timing.

Raw MJPEG and sensor samples enter a bounded background write queue independently
of preview encoding/network delivery. Stop drains accepted writes before closing.
Queue overflow or write failure is persisted as `recording_error` and fails QC;
hardware/SDK gaps still require hardware-side diagnosis. No zero-drop guarantee
is made. Reprocessing is rejected during upload and republishes the completion
payload atomically with a recoverable raw backup. Upload uses an explicit file
allowlist and SHA-256 checkpoints. Test acquisition without concurrent exports/uploads when diagnosing
USB or storage throughput. Deploy and restart the Windows collector to use this
layout; changing this checkout does not update an already running collector.

Queued upload jobs can be deleted from the data page. Deletion atomically cancels
the queued Future (or signals a worker waiting for capture to finish) before
removing the payload and local state. Upload startup takes the same lock, so a
cancelled task cannot recreate deleted directories. Only an active upload job
(including payload validation/hash reads) blocks deletion for upload safety.
An actively recording/converting episode is still protected; conversions waiting
in the executor queue are cancellable. Completed/failed uploads do not block deletion.
Deleting a local episode does not delete already-uploaded cloud objects.

## Drop Diagnostics

`source_manifest.json` embeds `recording_metadata.capture_build`, `capture_io`,
and per-camera `camera_diagnostics`. `capture-diagnostics-v2` indicates the build
with reduced preview/state-update load and cooperative background-work pausing.
`capture_io.source_frame_id_gaps` counts jumps observed before the write queue;
`overflow` counts rejected queued samples. Compare `accepted.cameraN` with the
camera's `written` count, and inspect `max_queue_wait_ms`, `max_write_ms`, and
hardware/host gap examples. These measurements do not prove a USB hardware fault.
Gap examples are capped at 100 events per camera; total event counts are retained.

During capture, preview runs at 4fps and no preview processing occurs without a
connected viewer. Background conversions yield between cameras; uploads/hash
scans yield between files/chunks. An already-running native computation or network
transfer is not preempted, so this is load reduction rather than full isolation.
For a controlled hardware test, wait for background jobs to finish, close all
viewer pages, and record 30-60 seconds with normal IMU enabled. If gaps persist,
compare against a separate diagnostic recording with `EGO_IMU_ENABLED=0` and a
collector restart. The latter deliberately lacks IMU and is not production data.
Also compare direct USB 3.x connection versus the current hub/cable. Keep the
resulting source manifests so SDK delivery gaps can be distinguished from writes.

### Optional triangle-iron pose sidecar

New recordings retain the rigid named `三角铁` separately from head/hand states.
`triangle_iron_pose.json` is saved when recording stops, before queued delivery
processing. Full-recording deliveries retain all helper samples; split exports
retain the corresponding source support interval. The file is published beside
the HDF5 and included in the same TOS payload. When absent,
no additional file is created. Existing deliveries that discarded this rigid
cannot recover its measured poses.

The sidecar preserves original mocap coordinates in millimeters, `xyzw`
quaternions, tracking status, measured marker slots (including missing slots),
source row/frame indices and original device timestamps in nanoseconds. No
spatial transform, interpolation or timestamp shift is applied to these samples.
`mocap_clock_mapping_at_export` records the export's affine clock mapping; apply
it once to align with cameras. If HDF5 alignment is subsequently adjusted, use
its current `mocap_timestamp_offset_ms` instead of the export snapshot offset.
The sidecar intentionally remains raw when HDF5 timing is edited. Tracking false
or missing poses must not be interpreted as valid measured rigid poses.
Published replay loads this local delivery file once, maps its raw timestamps
using the current HDF5 offset, and applies live slider corrections at query time.
Markers are independently interpolated without extrapolation or crossing gaps;
missing marker slots remain missing even when the rigid pose is valid. Conversely,
measured markers can remain visible when rigid pose tracking fails. The saved
`world_from_mocap` transform brings original SDK coordinates into the HDF5 world
frame. Overlay labels are `P1`, `P2`, `P3`, without Chinese rigid-name text.
