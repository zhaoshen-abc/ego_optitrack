# Collector default calibration

`default_handeye.json` is the full-precision VIO candidate
`he_ego641_vio_20261202`, explicitly authorized for future collector use on
2026-12-02. The source candidate retains `activated: false`; runtime installation
records the authorization separately and sets `activated: true` in its copy.

On the first profile access/recording after upgrading, the collector installs
this profile, selects it, binds head rigid ID 0, and records the previous profile
and head binding. The previous profile is not deleted. The migration runs once;
later operator selection or disabling is respected. Windows collectors must
pull the update and restart. Existing recordings keep their recorded snapshots.

Column vectors, cam0 optical coordinates to the mocap head-ring rigid (not
anatomical head), translation meters. Factory camera/IMU transforms are unchanged.
New raw export queries original mocap at camera time +45.200164003447924 ms.
Existing exports with +30.022 ms applied need only +15.178164003447922 ms extra.

## Reproduce the delivery update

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

## Limitations

VIO holdout: 241 frames, 8.42 mm position RMSE, 1.007 deg rotation RMSE.
Visual baseline: 4.29 mm, 0.776 deg; IMU did not improve holdout accuracy.
VIO segment query-offset spread is approximately 0.567 ms; independent gyro
temporal stability failed. Original 120 Hz mocap and tracking validity are
unavailable. Activation does not constitute physical accuracy certification.
