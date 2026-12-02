"""对已导出的 H5 应用新的头眼标定（T_head_cam0 + 动捕时偏），生成新版本，不覆盖原文件。

原理（与 delivery.convert_session 严格对齐）：

- 旧 H5 的 head_state 已按旧时偏映射为：
    t_exported_head = t_original_mocap - old_offset_ms
  即 H_old(t) 对应原始动捕时间 t + old_offset_ms。

- 新时偏 new_offset_ms 对应的查询为 t_original_mocap = t_camera + new_offset_ms。
  由于 H_old 已含 old_offset_ms，只需追加：
    H_new(t) = interpolate(H_old, t + delta_extra),  delta_extra = new_offset_ms - old_offset_ms

- camera_extrinsics 原公式（delivery.py#L845）：
    T_world_cam_i = T_world_head @ T_head_cam0 @ T_cam0_cam_i
  更新为：
    T_world_cam_i_new(t_i) = H_new(t_i) @ T_head_cam0_new @ T_cam0_cam_i
  其中 T_cam0_cam_i 直接取 H5 里现成的 cam2cam_extrinsic（cam0 为恒等）。

位置用线性插值，旋转用四元数 SLERP，不跨 gap、不向外推（越界帧写 NaN 并记录）。
hand_state 与 imu 保持不变（新时偏仅针对头环姿态查询；手部时钟需另行确认）。
"""

import json
import os
import shutil
import time
import uuid
from pathlib import Path

import h5py
import numpy as np

from .delivery import interpolate, qmatrix

# ---- 本次新标定（完整精度，来自标定结果） ----
NEW_T_HEAD_CAM0 = np.array([
    [0.5304341235, -0.4410898597,  0.7239332679,  0.0101160790],
    [0.0221892579, -0.8464538626, -0.5319995256, -0.0339845697],
    [0.8474357070,  0.2982542441, -0.4392005561, -0.0041610372],
    [0.0, 0.0, 0.0, 1.0],
])
NEW_OFFSET_MS = 45.917461208688184
OLD_OFFSET_MS = 30.022
MAX_STATE_GAP_NS = int(50e6)  # 与 delivery max_state_gap_ms 一致


def _slerp_interp(times, values, target, valid, max_gap_ns):
    """位置线性 / 四元数 SLERP 的统一插值（复用 delivery.interpolate）。"""
    return interpolate(times, values, target, valid, max_gap_ns, quaternion=values.shape[-1] == 4)


def _validate_transform(m):
    """校验 4x4 刚性变换：旋转正交、det=+1、最后一行 [0,0,0,1]。"""
    m = np.asarray(m, float)
    assert m.shape == (4, 4), "shape != (4,4)"
    assert np.allclose(m[3], [0, 0, 0, 1], atol=1e-9), "bottom row invalid"
    R = m[:3, :3]
    assert np.allclose(R.T @ R, np.eye(3), atol=1e-6), "rotation not orthogonal"
    assert abs(np.linalg.det(R) - 1) < 1e-6, "det(R) != +1"
    return m


def recalibrate_h5(old_h5_path, out_h5_path, new_T_head_cam0, new_offset_ms, old_offset_ms):
    """原地重算 head_state 与 camera_extrinsics 并写新 H5。

    返回 (report, invalid_head_indices)。
    """
    new_T_head_cam0 = _validate_transform(new_T_head_cam0)
    new_T_cam0_head = np.linalg.inv(new_T_head_cam0)
    delta_extra_s = (new_offset_ms - old_offset_ms) / 1000.0
    delta_extra_ns = delta_extra_s * 1e9

    report = {
        "old_offset_ms": old_offset_ms,
        "new_offset_ms": new_offset_ms,
        "delta_extra_ms": delta_extra_s * 1000.0,
        "delta_extra_ns": float(delta_extra_ns),
    }

    with h5py.File(old_h5_path, "r") as f:
        t_head = f["time_stamp/head_state"][:].astype(np.float64)  # ns
        pos = f["head_state/pos"][:]
        ori = f["head_state/ori"][:]
        N = len(t_head)
        valid = np.ones(N, bool)

        # 1) 主相机时间轴上的新 head_state
        new_pos, pos_ok = interpolate(t_head, pos, t_head + delta_extra_ns, valid, MAX_STATE_GAP_NS, quaternion=False)
        new_ori, ori_ok = interpolate(t_head, ori, t_head + delta_extra_ns, valid, MAX_STATE_GAP_NS, quaternion=True)
        head_ok = pos_ok & ori_ok
        invalid_head = np.flatnonzero(~head_ok)
        report["head_frames"] = int(N)
        report["head_invalid_frames"] = len(invalid_head)
        report["head_invalid_indices"] = invalid_head.tolist()

        # 2) 各相机世界轨迹（各自时间戳）
        camera_extrinsics = {}
        camera_report = {}
        for name in f["camera_extrinsics"]:
            t_i = f["time_stamp/frame/" + name][:].astype(np.float64)
            pi, p_ok = interpolate(t_head, pos, t_i + delta_extra_ns, valid, MAX_STATE_GAP_NS, quaternion=False)
            qi, q_ok = interpolate(t_head, ori, t_i + delta_extra_ns, valid, MAX_STATE_GAP_NS, quaternion=True)
            ok = p_ok & q_ok
            mats = np.tile(np.eye(4), (len(t_i), 1, 1))
            mats[:, :3, :3] = qmatrix(qi)
            mats[:, :3, 3] = pi
            t_cam0_cam = f["cam2cam_extrinsic/" + name][:] if name in f["cam2cam_extrinsic"] else np.eye(4)
            camera_extrinsics[name] = mats @ new_T_head_cam0 @ t_cam0_cam
            camera_report[name] = {
                "frames": int(len(t_i)),
                "invalid_frames": int((~ok).sum()),
                "uses_own_timestamp": True,
            }
        report["cameras"] = camera_report

        # 记录原 notes 供更新
        old_notes = json.loads(f["notes"][()]) if "notes" in f else {}

    # 3) 复制原 H5 并覆盖字段（视频/时间戳/索引/hand_state/imu 全部原样保留）
    shutil.copyfile(old_h5_path, out_h5_path)
    with h5py.File(out_h5_path, "r+") as f:
        f["head_state/pos"][:] = new_pos
        f["head_state/ori"][:] = new_ori
        for name, arr in camera_extrinsics.items():
            f["camera_extrinsics/" + name][:] = arr
        # 更新 provenance 备注
        new_notes = dict(old_notes)
        new_notes["recalibration"] = {
            "applied_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "old_offset_ms": old_offset_ms,
            "new_offset_ms": new_offset_ms,
            "delta_extra_ms": float(delta_extra_s * 1000.0),
            "new_T_head_cam0": new_T_head_cam0.tolist(),
            "note": "head_state 与 camera_extrinsics 已按新头眼标定重算；hand_state/imu 未变",
        }
        if "notes" in f:
            del f["notes"]
        f["notes"] = json.dumps(new_notes, ensure_ascii=False)

    return report, new_T_cam0_head, invalid_head


def build_output(old_job_dir, out_job_dir, new_T_head_cam0, new_offset_ms, old_offset_ms):
    """复制交付目录结构（AVI 用硬链接复用），写新 H5、新标定与验证报告。"""
    old_job = Path(old_job_dir)
    out_job = Path(out_job_dir)
    out_job.mkdir(parents=True, exist_ok=False)

    # 复制小文件（排除大 AVI 与临时检查点），AVI 用硬链接复用
    def ignore(dirpath, names):
        return [n for n in names if n.endswith(".avi") or n == ".tos_checkpoints"]

    shutil.copytree(old_job, out_job, dirs_exist_ok=True, ignore=ignore)
    # 硬链接 AVI
    for avi in old_job.rglob("*.avi"):
        rel = avi.relative_to(old_job)
        dst = out_job / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.exists():
            try:
                os.link(avi, dst)
            except OSError:
                shutil.copyfile(avi, dst)

    old_h5 = old_job / "episode_0000" / "episode_0000.hdf5"
    new_h5 = out_job / "episode_0000" / "episode_0000.hdf5"
    report, new_T_cam0_head, invalid_head = recalibrate_h5(
        old_h5, new_h5, new_T_head_cam0, new_offset_ms, old_offset_ms)

    # 写新标定快照（完整精度）
    handeye = {
        "schema": "ego-handeye-v1",
        "id": "he_recalib_%s" % time.strftime("%Y%m%d_%H%M%S"),
        "name": "新外参+时偏 %.6f ms (VIO 紧耦合)" % new_offset_ms,
        "T_cam0_head": new_T_cam0_head.tolist(),
        "T_head_cam0": new_T_head_cam0.tolist(),
        "offset_ms": new_offset_ms,
        "old_offset_ms": old_offset_ms,
        "delta_extra_ms": report["delta_extra_ms"],
        "note": "对已交付 H5 追加 delta_extra 时偏重算；不覆盖原始采集标定",
    }
    with open(out_job / "calibration" / "handeye.json", "w", encoding="utf-8") as f:
        json.dump(handeye, f, ensure_ascii=False, indent=2)

    # 验证报告
    inv_err = np.abs(new_T_head_cam0 @ new_T_cam0_head - np.eye(4)).max()
    R = new_T_head_cam0[:3, :3]
    report.update({
        "transform_validation": {
            "inv_error": float(inv_err),
            "orthogonal_error": float(np.abs(R.T @ R - np.eye(3)).max()),
            "det_R": float(np.linalg.det(R)),
            "translation_m": new_T_head_cam0[:3, 3].tolist(),
            "units": "translation in meters; timestamps int64 ns; offset in ms",
        },
        "frames_index_preserved": True,
        "hand_state_untouched": True,
        "imu_untouched": True,
        "source_old_h5": str(old_h5),
    })
    with open(out_job / "recalibration_report.json", "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    return out_job, report


def main():
    raise SystemExit("Legacy hardcoded calibration is disabled. Use: python -m app.recalibrate_delivery SOURCE --calibration JSON --out NEW_DIRECTORY")
    import argparse
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("old_job_dir", type=Path)
    ap.add_argument("--out", type=Path, default=None, help="输出目录；默认在 episode 目录下新建 recalib_* 目录")
    args = ap.parse_args()

    old_job = args.old_job_dir.resolve()
    out = args.out
    if out is None:
        out = old_job.parent / ("recalib_%s_%s" % (old_job.name[:8], time.strftime("%Y%m%d_%H%M%S")))

    out_job, report = build_output(old_job, out, NEW_T_HEAD_CAM0, NEW_OFFSET_MS, OLD_OFFSET_MS)
    print("输出目录:", out_job)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
