"""Standalone image-based cam0/head and mocap-clock refinement.

Run ``python -m app.triangle_refinement --help``. No recorder, server or
calibration activation code calls this module. All inputs are read-only.
"""
import argparse
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import uuid

import cv2
import h5py
import numpy as np
import scipy
from scipy.optimize import least_squares
from scipy.spatial.transform import Rotation

from .delivery import interpolate
from .delivery_replay import load_triangle

CAMERA = "CAMERA_HEAD_STEREO_FISHEYE_0"


@dataclass(frozen=True)
class RefinementConfig:
    search_radius: int = 22
    frame_step: int = 2
    min_brightness: int = 100
    min_area: float = 5.0
    max_area: float = 250.0
    min_circularity: float = 0.45
    max_axis_ratio: float = 2.0
    ambiguity_margin: float = 3.0
    min_ball_separation: float = 12.0
    max_center_shift: float = 2.0
    max_offset_change_ms: float = 100.0
    max_rotation_change_deg: float = 5.0
    max_translation_change_m: float = 0.05
    huber_px: float = 1.0
    max_nfev: int = 200
    holdout_block_seconds: float = 2.0
    holdout_every: int = 5
    min_train_frames: int = 80
    min_test_frames: int = 20
    min_time_span_seconds: float = 5.0
    max_heldout_rmse_px: float = 4.0
    max_heldout_p95_px: float = 8.0
    min_improvement_fraction: float = 0.05
    max_jacobian_condition: float = 1e6
    max_independent_offset_spread_ms: float = 8.0
    max_independent_translation_delta_mm: float = 10.0
    max_independent_rotation_delta_deg: float = 1.0

    def validate(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if not np.isfinite(value) or value <= 0:
                raise ValueError(field.name + " must be finite and positive")
            if field.type is int and (isinstance(value, bool) or int(value) != value):
                raise ValueError(field.name + " must be an integer")
        if self.search_radius < 4 or self.holdout_every < 2:
            raise ValueError("search_radius >= 4 and holdout_every >= 2 required")
        if self.min_area >= self.max_area or self.min_brightness > 255:
            raise ValueError("Invalid detector area or brightness limits")
        if self.min_circularity > 1 or self.min_improvement_fraction >= 1:
            raise ValueError("Invalid circularity or improvement fraction")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, payload):
    Path(path).write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def rigid_matrix(value):
    matrix = np.asarray(value, dtype=float)
    if matrix.shape != (4, 4) or not np.isfinite(matrix).all():
        raise ValueError("Expected finite 4x4 transform in meters")
    if not np.allclose(matrix[3], [0, 0, 0, 1], atol=1e-6, rtol=0):
        raise ValueError("Invalid homogeneous transform")
    rotation = matrix[:3, :3]
    if not np.allclose(rotation.T @ rotation, np.eye(3), atol=1e-6, rtol=0) or not np.isclose(np.linalg.det(rotation), 1, atol=1e-6, rtol=0):
        raise ValueError("Transform rotation must be in SO(3)")
    return matrix


def initial_calibration(payload):
    if "offset_ms" not in payload:
        raise ValueError("Initial JSON must explicitly contain full query offset_ms")
    offset = float(payload["offset_ms"])
    if not np.isfinite(offset):
        raise ValueError("Non-finite offset_ms")
    if payload.get("head_rigid_id", 0) != 0:
        raise ValueError("Only head rigid 0 / cam0 refinement is supported")
    if payload.get("camera", CAMERA) != CAMERA:
        raise ValueError("Initial calibration must refer to stereo left-eye cam0")
    if "T_head_cam0" in payload:
        matrix = rigid_matrix(payload["T_head_cam0"])
    elif "T_cam0_head" in payload:
        matrix = np.linalg.inv(rigid_matrix(payload["T_cam0_head"]))
    else:
        raise ValueError("Initial JSON needs T_head_cam0 or T_cam0_head")
    if "T_cam0_head" in payload:
        inverse = rigid_matrix(payload["T_cam0_head"])
        if not np.allclose(matrix @ inverse, np.eye(4), atol=1e-6, rtol=0):
            raise ValueError("Initial matrices are not inverses")
    return matrix, offset


def covered_window(times, valid, segments, queries, radius, max_gap):
    """Require valid continuous support over the *entire* offset search window.

    Checking just endpoints can bridge an invalid sample or a tracking gap.
    Prefix sums make this independent of the number of samples in the window.
    """
    times = np.asarray(times)
    valid = np.asarray(valid, bool)
    if valid.ndim > 1:
        valid = valid.all(axis=tuple(range(1, valid.ndim)))
    lo = np.searchsorted(times, queries - radius, side="right") - 1
    hi = np.searchsorted(times, queries + radius, side="left")
    supported = (lo >= 0) & (hi < len(times))
    lo, hi = np.clip(lo, 0, len(times)-1), np.clip(hi, 0, len(times)-1)
    bad_edges = np.diff(times) > max_gap
    if segments is not None:
        bad_edges |= np.diff(segments) != 0
    invalid = np.r_[0, np.cumsum(~valid)]
    edges = np.r_[0, np.cumsum(bad_edges)]
    return supported & (invalid[hi+1] == invalid[lo]) & (edges[hi] == edges[lo])


def _times(value, name):
    value = np.asarray(value)
    if value.ndim != 1 or len(value) < 2 or value.dtype.kind not in "iu" or np.any(np.diff(value) <= 0):
        raise ValueError(name + " needs strictly increasing integer nanosecond timestamps")
    return value.astype(np.int64)


class Recording:
    """Minimal published-delivery reader; no hand data or hidden collector state."""

    def __init__(self, root, triangle_id=None):
        self.root = Path(root).resolve()
        files = sorted(self.root.glob("*.hdf5"))
        if len(files) != 1:
            raise ValueError(str(self.root) + ": expected exactly one HDF5")
        self.hdf5 = files[0]
        manifest_path = self.root / "source_manifest.json"
        metadata = read_json(manifest_path).get("recording_metadata", {}) if manifest_path.exists() else {}
        with h5py.File(self.hdf5, "r") as f:
            if "mocap_state/head/pos" not in f:
                raise ValueError("Source-rate mocap_state/head is required; resampled legacy head_state is unsupported")
            if "mocap_timestamp_offset_ms" in f.attrs:
                self.applied_shift_ms = float(f.attrs["mocap_timestamp_offset_ms"])
            elif "timestamp_offset_ms" in metadata.get("time_sync", {}):
                self.applied_shift_ms = float(metadata["time_sync"]["timestamp_offset_ms"]) + float(f.attrs.get("manual_alignment_total_ms", 0))
            elif "offset_ms" in metadata.get("handeye", {}):
                self.applied_shift_ms = -float(metadata["handeye"]["offset_ms"]) + float(f.attrs.get("manual_alignment_total_ms", 0))
            else:
                raise ValueError("Unknown applied mocap timestamp shift; refusing to guess from initial calibration")
            if not np.isfinite(self.applied_shift_ms):
                raise ValueError("Invalid applied mocap timestamp shift")
            absolute_camera = _times(f["time_stamp/frame/" + CAMERA][:], "camera")
            absolute_head = _times(f["time_stamp/mocap_state"][:], "head")
            self.base = int(absolute_camera[0])
            self.ct = (absolute_camera - self.base) / 1e9
            self.ht = (absolute_head - self.base) / 1e9
            self.hp = f["mocap_state/head/pos"][:].astype(float)
            self.hq = f["mocap_state/head/ori"][:].astype(float)
            self.hv = f["mocap_state/head/valid"][:].astype(bool)
            if "mocap_state/head/ori_valid" in f:
                self.hv &= f["mocap_state/head/ori_valid"][:].astype(bool)
            self.hs = f["mocap_state/segment"][:] if "mocap_state/segment" in f else None
            self.max_gap = float(f["mocap_state"].attrs.get("max_gap_ns", 50_000_000)) / 1e9
            prefix = "camera_params/" + CAMERA + "/"
            model = f[prefix + "distortion_model"][()]
            if isinstance(model, bytes):
                model = model.decode()
            if not any(word in str(model).lower() for word in ("equidistant", "fisheye", "kannala")):
                raise ValueError("Only equidistant fisheye distortion is supported")
            self.K = f["distorted_camera_intrinsics/" + CAMERA][:].astype(float)
            self.D = f[prefix + "distortion_coeffs"][:].astype(float)
            self.width, self.height = int(f[prefix + "width"][()]), int(f[prefix + "height"][()])
            key = "meta_info/operator_info/hand_state"
            if key in f and int(json.loads(f[key][()]).get("head_id", 0)) != 0:
                raise ValueError("Recording is not bound to head rigid 0")
        if self.hp.shape != (len(self.ht), 3) or self.hq.shape != (len(self.ht), 4) or self.hv.shape != (len(self.ht),):
            raise ValueError("Invalid head trajectory shapes")
        if self.hs is not None and self.hs.shape != self.hv.shape:
            raise ValueError("Invalid head segment shape")
        norms = np.linalg.norm(self.hq, axis=1)
        self.hv &= np.isfinite(self.hp).all(axis=1) & np.isfinite(self.hq).all(axis=1) & (norms > .9) & (norms < 1.1)
        self.hq[self.hv] /= norms[self.hv, None]
        if self.K.shape != (3, 3) or self.D.shape != (4,) or not np.isfinite(self.K).all() or not np.isfinite(self.D).all() or min(self.K[0, 0], self.K[1, 1]) <= 0:
            raise ValueError("Invalid fisheye intrinsics")
        if self.width <= 0 or self.height <= 0 or not np.isfinite(self.max_gap) or self.max_gap <= 0:
            raise ValueError("Invalid resolution or interpolation gap")
        sidecar = self.root / "triangle_iron_pose.json"
        triangle_payload = read_json(sidecar)
        rigid_matrix(triangle_payload.get("world_from_mocap", np.eye(4)))
        # A drifting clock is not a constant query offset. Do not silently export one.
        if float(triangle_payload.get("mocap_clock_mapping_at_export", {}).get("scale_ppm", 0)) != 0:
            raise ValueError("Nonzero clock drift is unsupported by this constant-offset refinement")
        triangles = load_triangle(self.root, self.applied_shift_ms)
        if triangle_id is None:
            if len(triangles) != 1:
                raise ValueError("Expected one triangle; specify triangle_id for multiple rigids")
            triangle_id = next(iter(triangles))
        if str(triangle_id) not in triangles:
            raise ValueError("Triangle rigid ID not found: " + str(triangle_id))
        self.triangle_id = str(triangle_id)
        tr = triangles[self.triangle_id]
        absolute_triangle = _times(tr["times"], "triangle")
        self.tt = (absolute_triangle - self.base) / 1e9
        self.mp = tr["markers"] / 1000
        self.mv, self.ts = tr["marker_valid"], tr["segments"]
        self.video = self.root / "rgb" / (CAMERA + ".avi")
        if not self.video.is_file():
            self.video = self.root / (CAMERA + ".avi")
        if not self.video.is_file():
            raise ValueError("Missing left-eye AVI")
        self.inputs = [self.hdf5, self.video, sidecar]
        if manifest_path.exists():
            self.inputs.append(manifest_path)

    def stable_frames(self, offset, config):
        query = self.ct + (offset + self.applied_shift_ms) / 1000
        radius = config.max_offset_change_ms / 1000
        return covered_window(self.ht, self.hv, self.hs, query, radius, self.max_gap) & covered_window(self.tt, self.mv, self.ts, query, radius, self.max_gap)

    def project(self, indices, matrix, offset):
        indices = np.asarray(indices, int)
        if not len(indices):
            return np.empty((0, 3, 2)), np.empty((0, 3), bool)
        query = self.ct[indices] + (offset + self.applied_shift_ms) / 1000
        hp, hv = interpolate(self.ht, self.hp, query, self.hv, self.max_gap, segments=self.hs)
        hq, qv = interpolate(self.ht, self.hq, query, self.hv, self.max_gap, quaternion=True, segments=self.hs)
        mp, mv = interpolate(self.tt, self.mp, query, self.mv, self.max_gap, segments=self.ts)
        hr = Rotation.from_quat(np.where(qv[:, None], hq, [0, 0, 0, 1])).as_matrix()
        head_points = np.einsum("nji,nkj->nki", hr, mp - hp[:, None, :])
        camera_points = (head_points - matrix[:3, 3]) @ matrix[:3, :3]
        uv = cv2.fisheye.projectPoints(np.nan_to_num(camera_points).reshape(-1, 1, 3), np.zeros(3), np.zeros(3), self.K, self.D)[0].reshape(-1, 3, 2)
        valid = mv & hv[:, None] & qv[:, None] & (camera_points[:, :, 2] > .05) & np.isfinite(uv).all(axis=2)
        return uv, valid


def _blobs(roi, threshold, config):
    contours, _ = cv2.findContours((roi > threshold).astype("uint8"), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    blobs = []
    for contour in contours:
        area = cv2.contourArea(contour)
        perimeter = cv2.arcLength(contour, True)
        circularity = 4 * np.pi * area / perimeter**2 if perimeter > 0 else 0
        if not config.min_area < area < config.max_area or circularity < config.min_circularity:
            continue
        (cx, cy), radius = cv2.minEnclosingCircle(contour)
        if min(cx-radius, cy-radius) < 1 or cx+radius >= roi.shape[1]-1 or cy+radius >= roi.shape[0]-1:
            continue
        ellipse = cv2.fitEllipse(contour) if len(contour) >= 5 else None
        if ellipse and max(ellipse[1]) / max(min(ellipse[1]), 1) > config.max_axis_ratio:
            continue
        center = np.asarray(ellipse[0] if ellipse else (cx, cy))
        blobs.append(dict(center=center, area=float(area), circularity=float(circularity)))
    return blobs


def detect_ball(gray, prediction, config):
    """Return an image measurement, never the predicted point as a fallback."""
    if not np.isfinite(prediction).all():
        return None
    u, v = np.round(prediction).astype(int)
    radius = config.search_radius
    if u-radius < 0 or v-radius < 0 or u+radius >= gray.shape[1] or v+radius >= gray.shape[0]:
        return None
    roi = cv2.GaussianBlur(gray[v-radius:v+radius+1, u-radius:u+radius+1], (3, 3), .7)
    threshold = max(config.min_brightness, float(np.percentile(roi, 90)))
    candidates = _blobs(roi, threshold, config)
    for candidate in candidates:
        candidate["distance_px"] = float(np.linalg.norm(candidate["center"] + [u-radius, v-radius] - prediction))
    candidates.sort(key=lambda c: c["distance_px"])
    if not candidates or candidates[0]["distance_px"] > radius:
        return None
    if len(candidates) > 1 and candidates[1]["distance_px"] - candidates[0]["distance_px"] < config.ambiguity_margin:
        return None
    best = candidates[0]
    shifts = []
    for delta in (-12, 12):
        alternatives = _blobs(roi, np.clip(threshold+delta, 0, 254), config)
        if not alternatives:
            return None
        shifts.append(min(float(np.linalg.norm(c["center"] - best["center"])) for c in alternatives))
    if max(shifts) > config.max_center_shift:
        return None
    return dict(xy=(best["center"] + [u-radius, v-radius]).tolist(),
                distance_px=best["distance_px"], area_px=best["area"],
                circularity=best["circularity"], threshold=threshold,
                threshold_center_shift_px=max(shifts))


def collect(record, matrix, offset, config, output):
    indices = np.arange(len(record.ct))
    uv, valid = record.project(indices, matrix, offset)
    stable = record.stable_frames(offset, config)
    cap = cv2.VideoCapture(str(record.video))
    observations, details = [], []
    preview = None
    try:
        if not cap.isOpened() or int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) != len(indices):
            raise ValueError("AVI frame count must match delivered camera timestamps exactly")
        for index in indices:
            ok, frame = cap.read()
            if not ok:
                raise ValueError("AVI decode failed at frame " + str(index))
            if frame.shape[:2] != (record.height, record.width):
                raise ValueError("AVI resolution differs from calibration intrinsics")
            if index % config.frame_step or not stable[index] or not valid[index].all():
                continue
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            balls = [detect_ball(gray, p, config) for p in uv[index]]
            if any(ball is None for ball in balls):
                continue
            points = np.asarray([ball["xy"] for ball in balls])
            if min(np.linalg.norm(points[i]-points[j]) for i in range(3) for j in range(i)) < config.min_ball_separation:
                continue
            for marker, ball in enumerate(balls):
                observations.append([index, marker, *ball["xy"]])
                details.append(dict(frame=int(index), marker=marker, **ball))
            if preview is None:
                preview = frame.copy()
                for p, ball in zip(uv[index], balls):
                    cv2.drawMarker(preview, tuple(np.round(p).astype(int)), (0, 0, 255), cv2.MARKER_CROSS, 16, 1)
                    cv2.circle(preview, tuple(np.round(ball["xy"]).astype(int)), 6, (255, 255, 0), 1)
    finally:
        cap.release()
    output.mkdir()
    obs = np.asarray(observations, dtype=float).reshape(-1, 4)
    np.save(output / "detections.npy", obs)
    write_json(output / "detections.json", details)
    if preview is not None:
        if not cv2.imwrite(str(output / "detection_preview.jpg"), preview):
            raise OSError("Failed to write detection preview")
    summary = dict(record=str(record.root), triangle_id=record.triangle_id,
                   total_frames=len(indices), search_supported_frames=int(stable.sum()),
                   detected_frames=len(obs)//3, detection_points=len(obs),
                   applied_timestamp_shift_ms=record.applied_shift_ms)
    write_json(output / "detection_summary.json", summary)
    print(record.root.name + ": " + str(len(obs)//3) + " accepted frames", flush=True)
    return obs, summary


def _scales(config):
    return np.r_[np.full(3, np.deg2rad(config.max_rotation_change_deg)),
                 np.full(3, config.max_translation_change_m), config.max_offset_change_ms]


def decode_parameters(parameters, matrix, offset, config):
    delta = parameters * _scales(config)
    refined = matrix.copy()
    refined[:3, :3] = matrix[:3, :3] @ Rotation.from_rotvec(delta[:3]).as_matrix()
    refined[:3, 3] += delta[3:6]
    return refined, offset + delta[6]


def errors(records, observations, matrix, offset):
    parts = []
    for record, obs in zip(records, observations):
        if not len(obs):
            continue
        ids, reverse = np.unique(obs[:, 0].astype(int), return_inverse=True)
        uv, valid = record.project(ids, matrix, offset)
        markers = obs[:, 1].astype(int)
        error = uv[reverse, markers] - obs[:, 2:4]
        # The accepted set has fixed tracking support over the entire clock range.
        error[~valid[reverse, markers]] = 1000
        parts.append(error)
    return np.concatenate(parts) if parts else np.empty((0, 2))


def metrics(residuals):
    distance = np.linalg.norm(residuals, axis=1)
    if not len(distance):
        return dict(points=0, rmse_px=None, median_px=None, p95_px=None)
    return dict(points=len(distance), rmse_px=float(np.sqrt(np.mean(distance**2))),
                median_px=float(np.median(distance)), p95_px=float(np.percentile(distance, 95)))


def split_observations(records, observations, config):
    train, test = [], []
    for record, obs in zip(records, observations):
        blocks = np.floor(record.ct[obs[:, 0].astype(int)] / config.holdout_block_seconds).astype(int)
        heldout = blocks % config.holdout_every == 0
        train.append(obs[~heldout])
        test.append(obs[heldout])
    return train, test


def fit_observations(records, observations, matrix, offset, config):
    """Fit training blocks only and return a candidate plus explicit quality gates."""
    train, test = split_observations(records, observations, config)
    count_train, count_test = sum(len(o)//3 for o in train), sum(len(o)//3 for o in test)
    reasons = []
    if count_train < config.min_train_frames:
        reasons.append("insufficient_training_frames")
    if count_test < config.min_test_frames:
        reasons.append("insufficient_heldout_frames")
    spans = [float(np.ptp(r.ct[o[:, 0].astype(int)])) for r, o in zip(records, observations) if len(o)]
    if not spans or max(spans) < config.min_time_span_seconds:
        reasons.append("insufficient_motion_duration")
    if reasons:
        return None, dict(status="failed", reasons=reasons, train_frames=count_train, heldout_frames=count_test)

    def residual(parameters, subset):
        new_matrix, new_offset = decode_parameters(parameters, matrix, offset, config)
        return errors(records, subset, new_matrix, new_offset).ravel()

    fit = least_squares(lambda p: residual(p, train), np.zeros(7), bounds=(-np.ones(7), np.ones(7)),
                        loss="huber", f_scale=config.huber_px, max_nfev=config.max_nfev,
                        diff_step=1e-4, x_scale="jac")
    refined, new_offset = decode_parameters(fit.x, matrix, offset, config)
    before = metrics(errors(records, test, matrix, offset))
    after = metrics(errors(records, test, refined, new_offset))
    singular = np.linalg.svd(fit.jac, compute_uv=False)
    rank = int(np.sum(singular > singular[0]*1e-8)) if singular[0] > 0 else 0
    condition = float(singular[0]/singular[-1]) if singular[-1] > 0 else None
    if not fit.success:
        reasons.append("optimizer_not_converged")
    if rank < 7 or condition is None or condition > config.max_jacobian_condition:
        reasons.append("insufficient_observability")
    delta = fit.x * _scales(config)
    if np.max(np.abs(fit.x)) > .98 or np.linalg.norm(delta[:3]) > np.deg2rad(config.max_rotation_change_deg) or np.linalg.norm(delta[3:6]) > config.max_translation_change_m:
        reasons.append("search_limit_reached")
    if after["rmse_px"] > config.max_heldout_rmse_px or after["p95_px"] > config.max_heldout_p95_px:
        reasons.append("heldout_error_too_large")
    if after["rmse_px"] > before["rmse_px"]*(1-config.min_improvement_fraction):
        reasons.append("heldout_improvement_too_small")
    per_record, independent_offsets = [], []
    for i, record in enumerate(records):
        entry = dict(record=str(record.root),
                     heldout_before=metrics(errors([record], [test[i]], matrix, offset)),
                     heldout_after=metrics(errors([record], [test[i]], refined, new_offset)))
        if len(test[i]) and entry["heldout_after"]["rmse_px"] > entry["heldout_before"]["rmse_px"]*1.1:
            reasons.append("record_heldout_regressed:" + str(i))
        if len(records) > 1 and len(train[i])//3 >= config.min_train_frames:
            subset = [o if k == i else o[:0] for k, o in enumerate(train)]
            single = least_squares(lambda p: residual(p, subset), fit.x, bounds=(-np.ones(7), np.ones(7)),
                                   loss="huber", f_scale=config.huber_px, max_nfev=config.max_nfev,
                                   diff_step=1e-4, x_scale="jac")
            sm, so = decode_parameters(single.x, matrix, offset, config)
            entry.update(independent_offset_ms=float(so), independent_converged=bool(single.success),
                         independent_rotation_difference_deg=float(np.rad2deg((Rotation.from_matrix(sm[:3, :3]).inv()*Rotation.from_matrix(refined[:3, :3])).magnitude())),
                         independent_translation_difference_mm=float(np.linalg.norm(sm[:3, 3]-refined[:3, 3])*1000))
            single_singular = np.linalg.svd(single.jac, compute_uv=False)
            single_rank = int(np.sum(single_singular > single_singular[0]*1e-8)) if single_singular[0] > 0 else 0
            entry["independent_jacobian_rank"] = single_rank
            independent_offsets.append(so)
            if not single.success:
                reasons.append("independent_fit_not_converged:" + str(i))
            if single_rank < 7:
                reasons.append("independent_fit_unobservable:" + str(i))
            if entry["independent_translation_difference_mm"] > config.max_independent_translation_delta_mm or entry["independent_rotation_difference_deg"] > config.max_independent_rotation_delta_deg:
                reasons.append("independent_extrinsics_inconsistent:" + str(i))
        per_record.append(entry)
    spread = float(np.ptp(independent_offsets)) if len(independent_offsets) > 1 else None
    if spread is not None and spread > config.max_independent_offset_spread_ms:
        reasons.append("independent_offsets_inconsistent")
    report = dict(status="needs_review" if reasons else "passed", reasons=reasons,
                  train_frames=count_train, heldout_frames=count_test,
                  train_before=metrics(errors(records, train, matrix, offset)),
                  train_after=metrics(errors(records, train, refined, new_offset)),
                  heldout_before=before, heldout_after=after,
                  optimizer_success=bool(fit.success), optimizer_message=str(fit.message),
                  nfev=int(fit.nfev), jacobian_rank=rank, scaled_jacobian_condition=condition,
                  independent_offset_spread_ms=spread, per_record=per_record,
                  rotation_change_deg=float(np.rad2deg(np.linalg.norm(delta[:3]))),
                  translation_change_mm=float(np.linalg.norm(delta[3:6])*1000),
                  offset_change_ms=float(new_offset-offset))
    return (refined, float(new_offset)), report


def render_video(record, observations, initial, candidate, output):
    import imageio_ffmpeg
    cap = cv2.VideoCapture(str(record.video))
    fps = cap.get(cv2.CAP_PROP_FPS)
    if not cap.isOpened() or not np.isfinite(fps) or fps <= 0:
        cap.release()
        raise ValueError("Cannot open video or invalid FPS")
    ids = np.arange(len(record.ct))
    old, old_valid = record.project(ids, *initial)
    new, new_valid = record.project(ids, *candidate)
    lookup = {}
    for index, marker, u, v in observations:
        lookup.setdefault(int(index), []).append((round(u), round(v)))
    command = [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
               "-s", str(record.width)+"x"+str(record.height), "-r", str(fps), "-i", "pipe:0", "-an",
               "-c:v", "libx264", "-preset", "fast", "-crf", "19", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output)]
    # Redirect stderr to disk so a long encoder error cannot deadlock the pipe.
    log = output.with_suffix(".encoder.log")
    with log.open("wb") as stderr:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=stderr)
        try:
            for index in ids:
                ok, frame = cap.read()
                if not ok:
                    raise ValueError("Video decode failed during rendering")
                for points, valid, color in ((old[index], old_valid[index], (30, 80, 255)), (new[index], new_valid[index], (60, 240, 60))):
                    inside = valid & (points[:, 0] >= 0) & (points[:, 0] < record.width) & (points[:, 1] >= 0) & (points[:, 1] < record.height)
                    for marker in np.flatnonzero(inside):
                        pixel = tuple(np.round(points[marker]).astype(int))
                        cv2.drawMarker(frame, pixel, color, cv2.MARKER_CROSS, 16, 2)
                    if inside.all():
                        cv2.polylines(frame, [np.round(points).astype("int32")], True, color, 1, cv2.LINE_AA)
                for pixel in lookup.get(index, []):
                    cv2.circle(frame, pixel, 6, (255, 255, 0), 1, cv2.LINE_AA)
                cv2.rectangle(frame, (0, 0), (record.width, min(80, record.height)), (15, 15, 15), -1)
                cv2.putText(frame, "RED original | GREEN candidate | CYAN detection", (15, 30), cv2.FONT_HERSHEY_SIMPLEX, .7, (255, 255, 255), 1)
                cv2.putText(frame, "t=%.3fs full query offset=%+.3fms" % (record.ct[index], candidate[1]), (15, 60), cv2.FONT_HERSHEY_SIMPLEX, .6, (255, 255, 255), 1)
                process.stdin.write(frame.tobytes())
            process.stdin.close()
            if process.wait() != 0:
                raise RuntimeError("H264 encoder failed; see " + str(log))
        finally:
            cap.release()
            if process.poll() is None:
                process.kill()
                process.wait()
            if not process.stdin.closed:
                process.stdin.close()


def refine(recording_dirs, initial_json, output_dir, config=None, triangle_id=None, render=False):
    """Return report; write a refined import JSON only when quality gates pass.

    `initial_json` may be a path or a dict. `output_dir` must not exist and must
    not be inside any input directory. Failed fits retain diagnostic artifacts.
    """
    config = config or RefinementConfig()
    config.validate()
    roots = [Path(p).resolve() for p in recording_dirs]
    if not roots or len(set(roots)) != len(roots):
        raise ValueError("Provide one or more distinct delivery directories")
    output = Path(output_dir).resolve()
    if any(output == root or root in output.parents for root in roots):
        raise ValueError("Output must be outside all input directories")
    initial_bytes = None if isinstance(initial_json, dict) else Path(initial_json).read_bytes()
    payload = json.loads(json.dumps(initial_json)) if initial_bytes is None else json.loads(initial_bytes)
    matrix, offset = initial_calibration(payload)
    output.mkdir(parents=True, exist_ok=False)
    write_json(output / "initial_calibration.json", payload)
    write_json(output / "config.json", asdict(config))
    try:
        source_stats = {}
        for root in roots:
            paths = list(root.glob("*.hdf5")) + [root / "triangle_iron_pose.json", root / "source_manifest.json",
                                                root / "rgb" / (CAMERA + ".avi"), root / (CAMERA + ".avi")]
            for path in paths:
                if path.is_file():
                    stat = path.stat()
                    source_stats[path] = (stat.st_size, stat.st_mtime_ns)
        records = [Recording(root, triangle_id) for root in roots]
        provenance = []
        for record in records:
            for path in record.inputs:
                provenance.append(dict(path=str(path), bytes=path.stat().st_size, sha256=sha256(path)))
        if not isinstance(initial_json, dict):
            path = Path(initial_json).resolve()
            provenance.append(dict(path=str(path), bytes=len(initial_bytes), sha256=hashlib.sha256(initial_bytes).hexdigest()))
        write_json(output / "inputs.json", provenance)
        write_json(output / "runtime.json", dict(numpy=np.__version__, scipy=scipy.__version__,
                                                 opencv=cv2.__version__, h5py=h5py.__version__,
                                                 implementation_sha256=sha256(__file__)))
        collected = [collect(r, matrix, offset, config, output / ("record_%03d" % i)) for i, r in enumerate(records)]
        observations = [item[0] for item in collected]
        candidate, report = fit_observations(records, observations, matrix, offset, config)
        for path, snapshot in source_stats.items():
            stat = path.stat()
            if (stat.st_size, stat.st_mtime_ns) != snapshot:
                raise ValueError("Input changed during refinement: " + str(path))
        if initial_bytes is not None and sha256(initial_json) != hashlib.sha256(initial_bytes).hexdigest():
            raise ValueError("Initial calibration changed during refinement; use a frozen snapshot")
        report.update(schema="triangle-refinement-report-v1", config=asdict(config),
                      recordings=[item[1] for item in collected], activated=False,
                      holdout_rule="Camera-time blocks; block_index % holdout_every == 0 held out; training-only fit",
                      limitations="Fixed intrinsics. Appearance centers, not certified physical sphere centers. No rolling-shutter or clock-drift fit. Local Jacobian rank is a diagnostic, not an accuracy certificate.")
        if candidate is not None:
            refined, new_offset = candidate
            artifact = dict(schema="ego-handeye-v1", id="he_triangle_" + uuid.uuid4().hex[:12],
                            name="Triangle image head-eye refinement", head_rigid_id=0, camera=CAMERA,
                            T_head_cam0=refined.tolist(), T_cam0_head=np.linalg.inv(refined).tolist(),
                            offset_ms=new_offset, offset_rule="t_original_mocap_query = t_camera + offset_ms / 1000",
                            mocap_timestamp_offset_ms=-new_offset,
                            units="translation meters; column vectors; T_cam0_head maps head to cam0 optical coordinates",
                            created_at=datetime.now(timezone.utc).isoformat(),
                            activated=False, physical_accuracy_certified=False,
                            validation_status="image_reprojection_" + report["status"],
                            recommended_for_import=report["status"] == "passed", quality_report="report.json",
                            prior_offset_ms=offset,
                            delivered_query_offsets=[dict(record=str(r.root), applied_timestamp_shift_ms=r.applied_shift_ms,
                                                          query_offset_ms=new_offset+r.applied_shift_ms) for r in records],
                            note="Candidate only, not activated. Read quality report before importing. Do not apply raw and delivered query offsets together.")
            write_json(output / "candidate_calibration.json", artifact)
            if report["status"] == "passed":
                write_json(output / "refined_calibration.json", artifact)
            # Save signed residuals for both splits without any residual-based filtering.
            train, test = split_observations(records, observations, config)
            for i, record in enumerate(records):
                rows = []
                for split, subset in ((0, train[i]), (1, test[i])):
                    old_error = errors([record], [subset], matrix, offset)
                    new_error = errors([record], [subset], *candidate)
                    if len(subset):
                        rows.append(np.column_stack((subset, np.full(len(subset), split), old_error, new_error)))
                np.save(output / ("record_%03d" % i) / "residuals.npy", np.concatenate(rows) if rows else np.empty((0, 9)))
            write_json(output / "report.json", report)
            if render:
                for i, record in enumerate(records):
                    render_video(record, observations[i], (matrix, offset), candidate, output / ("record_%03d_projection.mp4" % i))
        write_json(output / "report.json", report)
        return report
    except Exception as exc:
        write_json(output / "failure.json", dict(status="failed", error_type=type(exc).__name__, error=str(exc)))
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recordings", nargs="+", type=Path, help="Published delivery directories from the SAME head mounting")
    parser.add_argument("--initial", required=True, type=Path, help="Near-correct head-eye JSON with full query offset_ms")
    parser.add_argument("--out", required=True, type=Path, help="New output directory outside the input deliveries")
    parser.add_argument("--triangle-id", help="Required if a sidecar contains multiple triangle rigids")
    parser.add_argument("--render", action="store_true", help="Render full-resolution H264 projection videos")
    defaults = RefinementConfig()
    for field in fields(defaults):
        parser.add_argument("--" + field.name.replace("_", "-"), type=field.type, default=getattr(defaults, field.name))
    args = parser.parse_args(argv)
    config = RefinementConfig(**{field.name: getattr(args, field.name) for field in fields(defaults)})
    try:
        report = refine(args.recordings, args.initial, args.out, config, args.triangle_id, args.render)
    except (ValueError, OSError, RuntimeError, KeyError) as exc:
        print("Refinement failed: " + str(exc))
        return 1
    print(json.dumps(dict(status=report["status"], reasons=report["reasons"], output=str(args.out.resolve())), indent=2))
    return 0 if report["status"] == "passed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
