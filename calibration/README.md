# Collector default calibration

`default_handeye.json` is the full-precision triangle-image calibration
`he_triangle_image_20261203`, explicitly authorized for future collector use on
2026-12-03. The source candidate retains `activated: false`; runtime installation
records the authorization separately and sets `activated: true` in its copy.

On the first profile access/recording after upgrading, the collector installs
this profile, selects it, binds head rigid ID 0, and records the previous profile
and head binding. The previous profile is not deleted. The migration runs once;
later operator selection or disabling is respected. Windows collectors must
pull the update and restart. Existing recordings keep their recorded snapshots.

Column vectors, cam0 optical coordinates to the mocap head-ring rigid (not
anatomical head), translation meters. Factory camera/IMU transforms are unchanged.
The profile's calibrated original-mocap query offset is +26.00895353419544 ms
(equivalent timestamp shift -26.00895353419544 ms). Existing independent
`data/time_sync.json` state is NOT overwritten by the spatial default rollout;
new recordings keep using that state. Without an existing time state or explicit
clock mapping, initial clock migration uses this new profile offset. Use replay
alignment to explicitly update the independent offset when needed.
The previous VIO profile is archived in `candidates/he_ego641_vio_20261202.json`.

## Reproduce a delivery update

From this repository, with numpy and h5py installed:

```sh
python -m app.recalibrate_delivery /path/to/original-delivery --calibration /path/to/full-precision/handeye.json --out /path/to/new-version
```

The output must not exist. Original input hashes, calibration IDs, formulas,
modified datasets and invalid row indices are in `recalibration_report.json`.
Head position uses linear interpolation and xyzw orientation uses SLERP.
Timestamps, source-frame indices, factory extrinsics, hands and IMU are preserved.
Unsupported rows are NaN with `head_state/valid` and
`provenance/camera_extrinsics_valid/<camera>` masks. Honor these masks.
Read AVI correspondence from source-frame provenance, not H5 row number.
Original processing/validation conclusions are historical, not certification
of the updated trajectories. Reprocessing an updated H5 is rejected.

## Triangle-image calibration

`candidates/he_triangle_image_20261203.json` retains the full-precision result
from `/home/tiger/triangle-refinement-20261203/calibration_candidate.json`.
It was initially imported without activation. Subsequent explicit authorization
on 2026-12-03 promoted it to `default_handeye.json` for collector rollout.
The original candidate artifact remains unchanged and retains `activated: false`.

To explicitly import it on another collector, run from the repository root:

```sh
python -c "import json,hashlib; from pathlib import Path; from app.handeye import import_item; p=Path('calibration/candidates/he_triangle_image_20261203.json'); t=p.read_text(encoding='utf-8'); d=json.loads(t); d['source_sha256']=hashlib.sha256(t.encode('utf-8')).hexdigest(); print(import_item('',json.dumps(d),item_id=d['id'])['id'])"
```

Importing does not select the candidate or update time-sync state. Explicit-ID
imports refuse conflicting existing profiles; identical imports are idempotent.
The default import workflow still generates a new ID when none is specified.

`T_cam0_head` maps head rigid ID 0 to the left-eye optical frame; translation
units are meters, and both inverse directions are supplied. For original mocap,
query at camera time +26.00895353419544 ms, or equivalently shift original mocap
timestamps by -26.00895353419544 ms, never both. For these two deliveries already
shifted by -45.200164 ms, query the delivered head AND triangle tracks at camera
time -19.19121046580456 ms. Factory equidistant intrinsics remain unchanged.

Read-only reproduction on episodes 000005 and 000006 confirmed 2370 observations
and 510 held-out points: RMSE 7.350233 -> 2.892347 px, median 6.193824 -> 1.730471 px,
P95 12.504267 -> 5.421513 px. Rotation determinant is 1 within floating precision,
orthogonality error 2.22e-16 and inverse error 1.11e-16. The original input SHA256
is `b75b722cbf8d05da5d466e75944990f884fc58e5b008da570ae341bbcb45c8f9`.
Independent offsets differ (+27.141482 and +24.234136 ms); this is not subpixel
accuracy or metrological certification. Default activation was separately authorized.

## Previous VIO Limitations

VIO holdout: 241 frames, 8.42 mm position RMSE, 1.007 deg rotation RMSE.
Visual baseline: 4.29 mm, 0.776 deg; IMU did not improve holdout accuracy.
VIO segment query-offset spread is approximately 0.567 ms; independent gyro
temporal stability failed. Original 120 Hz mocap and tracking validity are
unavailable. Activation does not constitute physical accuracy certification.
