# Manual replay alignment

The episode replay dialog supports a per-confirmation timestamp correction in
the range -500 to +500 milliseconds, with 1 ms slider steps and +/-15 ms buttons.
Positive values move mocap sample timestamps later. Preview therefore queries
the existing mocap state at `camera_time - offset`. Camera timestamps, video
frame indices, AVI files, IMU timestamps and factory extrinsics are unchanged.
This is manual synchronization, not a new spatial or physical calibration.

Preview is temporary and per browser request. Confirmation edits only the local
published delivery, never the collector's calibration profile. Each successful
confirmation resets the slider to zero and displays the recorded absolute offset.
The button is now "write and record": it also updates independent persistent
time-sync state in `data/time_sync.json` using the corrected HDF5's absolute
`mocap_timestamp_offset_ms`, not current global state plus the slider delta.
A zero slider records the existing HDF5's offset without rewriting its payload.
Unknown legacy baseline offsets cannot be recorded as a future acquisition default.
Recordings snapshot this state at start; export applies that snapshot once instead
of adding the historical handeye query offset. Subsequent spatial profile selection
does not modify this state. The first migration preserves the previous effect:
a +45.200 ms mocap query offset is a -45.200 ms mocap timestamp shift.
The HDF5 revision must match the opened replay; stale/repeated confirmations are
rejected. Active uploads prevent saving. Pending uploads are cancelled and any
existing checkpoint is marked `needs_upload`, retaining its original cloud path.
Neither recovery nor the start button uploads modified files until the user
explicitly queues them with the row upload or upload-all button.

The independent `time_stamp/mocap_state` is shifted once. Its source positions,
orientations, tracking masks and source-row indices remain unchanged. Camera-
primary `head_state` and `hand_state` are resampled onto the unchanged image clock
for schema compatibility. All camera world trajectories and their validity masks
are rebuilt from the corrected head samples and fixed head-to-camera transforms.
Head-to-camera transforms are stored in `mocap_state/head_to_camera` to support
subsequent adjustments even when a large shift temporarily invalidates all images.
Linear interpolation/SLERP preserve gap and segment gates; there is no extrapolation.
Unsupported rows remain present with false masks and NaN coordinates, preserving
video provenance. Confidence masks are resampled with the same time correction.

For older deliveries without independent mocap samples, original primary-camera
states are first preserved as a `mocap_state` timeline labelled as legacy samples.
This does not recover missing high-rate data or bridge primary-camera frame gaps.

The original HDF5 and a correction report are backed up in the episode's control
state directory, under `alignment_backups`. They are not replay dependencies or
upload payloads. A staged HDF5 is structurally validated before atomic replacement;
validation failure leaves the original unchanged. History, input SHA256, formulas,
modified dataset names and unsupported camera rows are retained in HDF5 attributes.
The published source manifest and validation report are updated without creating
additional files in the cloud-format payload directory.
