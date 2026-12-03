# Standalone Triangle Head-Eye Refinement

This optional offline tool refines a near-correct cam0/head transform and a
constant mocap query offset from image measurements of three reflective balls.
It is not connected to the recorder, web UI, delivery generation or calibration
activation. It never downloads cloud objects or modifies input deliveries.

## Installation and CLI

From the repository root, install the optional dependencies:

```sh
python -m pip install -r requirements-refinement.txt
python -m app.triangle_refinement /path/to/episode_1 /path/to/episode_2 \
  --initial /path/to/initial_handeye.json \
  --out /path/to/new_refinement_directory --render
```

One recording is sufficient. Multiple recordings must use the SAME physical
head mounting. `--render` is optional and produces H264 MP4 videos using the
imageio-ffmpeg executable. The output directory must be new and outside all
input recording directories. Re-running requires a new output directory.
Use immutable local deliveries and a frozen initial JSON: changed input file
size/mtime or a changed initial-calibration hash aborts the fit before export.

All numeric detector, optimizer and quality settings are exposed as CLI flags;
see `python -m app.triangle_refinement --help`. Typical adjustments:

```sh
--search-radius 30 --max-area 400 --frame-step 2 --max-offset-change-ms 60
```

Defaults search within 22 pixels of the initial projection. Increasing the
search radius also increases the chance of false matches. This is a *local*
refiner, not a global detector or a replacement for an initial calibration.

Exit codes: `0` passed, `2` insufficient data / needs review, `1` input or runtime
error. Do not treat file existence or exit code 0 as metrological certification.

## Python API

```python
from app.triangle_refinement import RefinementConfig, refine

report = refine(
    recording_dirs=["/path/to/episode_1", "/path/to/episode_2"],
    initial_json="/path/to/initial_handeye.json",  # or an in-memory dict
    output_dir="/path/to/new_refinement_directory",
    config=RefinementConfig(search_radius=22, max_offset_change_ms=100),
    triangle_id=None,  # specify string rigid ID if more than one is present
    render=False,
)
if report["status"] == "passed":
    # A refined_calibration.json is available for explicit, separate import.
    pass
```

## Input Contract

Each directory must contain:

- Exactly one published HDF5 with source-rate `mocap_state/head/{pos,ori,valid}`,
  `time_stamp/mocap_state`, and `time_stamp/frame/CAMERA_HEAD_STEREO_FISHEYE_0`.
  Head positions are in meters and quaternions in xyzw order. Legacy resampled
  `head_state` alone is deliberately unsupported.
- `triangle_iron_pose.json` using `triangle-iron-pose-v1`, original mocap
  timestamps in nanoseconds, three marker coordinates in mm and xyzw
  quaternions. The sidecar world transform maps markers into the same world as
  the HDF5 head trajectory. Nonzero clock drift is rejected.
- `rgb/CAMERA_HEAD_STEREO_FISHEYE_0.avi` (or the same file at directory root).
  Frame count must equal the delivered camera timestamp count. Video indices
  are delivered row indices, not raw collector source frame IDs.
- HDF5 factory `distorted_camera_intrinsics` and `camera_params` with finite
  equidistant fisheye coefficients, width and height matching the AVI.
- A known applied mocap timestamp shift, preferably the HDF5
  `mocap_timestamp_offset_ms` attribute. Otherwise source_manifest recording
  time_sync / handeye metadata plus manual alignment is used. Missing clock
  provenance is rejected rather than guessed from the initial calibration.

Only head rigid 0 and stereo left-eye cam0 are currently supported. Hand pose
datasets, other camera videos and source collector directories are not needed.

The initial JSON must explicitly contain finite `offset_ms`, plus
`T_head_cam0` and/or `T_cam0_head`. If both are supplied they must be inverses.
Use full-precision JSON, column-vector transforms and translation in meters.
The tool does not interpret matrix translation as mm or guess the offset sign.

## Coordinate and Clock Rules

```text
p_cam0 = T_cam0_head @ p_head
T_head_cam0 = inverse(T_cam0_head)
T_world_cam0(t_camera) = T_world_head(t_raw_query) @ T_head_cam0
t_raw_query = t_camera + offset_ms / 1000
```

For a delivered trajectory whose timestamps already have a shift `s_ms`:

```text
t_delivered_query = t_camera + (offset_ms + s_ms) / 1000
```

For example, `s_ms=-45.200164` and a new full `offset_ms=26.008954` imply a
delivered query correction of `-19.191210 ms`. To map original mocap timestamps
to camera time instead, apply `-offset_ms`. These are alternative conventions:
never apply the raw and delivered query corrections together. Each output JSON
includes explicit per-record delivered query corrections, so different export
shifts can safely participate in one common-offset fit.

## Detection and Fitting

The initial calibration projects all three markers using the unmodified factory
fisheye model. Each prediction seeds a local grayscale ROI, Gaussian smoothing,
adaptive bright threshold, compact contour filtering and ellipse-center fit.
Ambiguous candidates, clipped blobs, elongated highlights and duplicate ball
matches are rejected. Centers must remain stable under two nearby thresholds.
The detector returns image measurements; it never substitutes predictions for
missing detections. Accepted frames require all three balls.

Tracking support is checked across the entire requested clock search interval,
including intermediate invalid samples, segments and gaps. No extrapolation is
allowed. Head quaternions are interpolated with shortest-path spherical/linear
interpolation and marker positions linearly interpolated.

The solver uses Huber-robust least squares over a local rotation correction,
translation correction and one full query offset. Default limits are +/-100 ms,
5 degrees and 50 mm; fits reaching the limits require review. Intrinsics remain
fixed. Detections are frozen before fitting, not reselected by final residuals.

Every fifth 2-second camera-time block is held out. Only training blocks are
fitted; no final all-data refit silently invalidates the holdout metric.

## Quality Gates and Outputs

Default gates require at least 80 training frames, 20 held-out frames, five
seconds of observed motion, optimizer convergence, a full-rank scaled local
Jacobian, held-out RMSE <=4 px, P95 <=8 px and >=5% RMSE improvement. Multiple
recordings are checked for held-out regression and independent offset spread
(<=8 ms when independent fits have sufficient observations). Thresholds are
configurable but should not be relaxed just to obtain a passing status.
Independent fits must also be observable and differ from the joint extrinsics
by at most 10 mm / 1 degree by default.

Outputs include:

- `refined_calibration.json`: import-compatible `ego-handeye-v1`, written only
  on `passed`. It is never activated automatically.
- `candidate_calibration.json`: fitted transforms and offsets, including a
  non-recommended candidate when quality gates require review.
- `report.json`: before/after training and holdout metrics, reasons, optimizer
  and observability diagnostics, independent recording checks and limitations.
- `initial_calibration.json`, `config.json`, `inputs.json`: exact initial
  payload, settings and input SHA256 provenance. No credentials are written.
- `runtime.json`: dependency versions and implementation SHA256.
- `record_NNN/detections.npy`: rows `[delivered_frame, marker, x_px, y_px]`.
  `detections.json` includes shape/threshold diagnostics; preview JPEG and
  detection summary are also saved when measurements exist.
- `record_NNN/residuals.npy`: columns `[frame, marker, x, y, split,
  old_dx, old_dy, new_dx, new_dy]`; split 0 is training, 1 is held out.
- `record_NNN_projection.mp4`: optional red original / green candidate / cyan
  detected-center overlay. Encoder logs are retained beside each video. Video
  playback retains the source AVI FPS; timestamp labels show actual camera time
  even if capture frame gaps were present.
- `failure.json`: diagnostic for input/runtime exceptions. No importable refined
  result is created when data are insufficient to fit.

Passing means improved image consistency on these recordings, not subpixel or
certified physical accuracy. Motion blur, sphere appearance-center bias, factory
intrinsic errors, rolling shutter and clock drift can leave systematic residuals.
Inspect the detection preview, holdout metrics and video before explicit import.

## Tests

```sh
python -m unittest discover -s tests -p 'test_triangle_refinement.py' -v
```

Tests cover clock shift invariance, tracking gaps, detector rejection, synthetic
joint transform/offset recovery, train/holdout separation, unobservable static
motion, input provenance validation, input safety and pass/review output behavior.
