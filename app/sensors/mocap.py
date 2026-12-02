# -*- coding: utf-8 -*-
"""LuMo 动捕数据源：120Hz 刚体 + Marker，输出结构化帧。"""
import collections
import math
import sys
import threading
import time

from .. import config, state, util
from ..recorder import RECORDER
from ..rigids import display_only


class MocapSource(threading.Thread):
    def __init__(self):
        threading.Thread.__init__(self, daemon=True)
        self.offset = None
        self.offsets = collections.deque(maxlen=240)
        self.rigids = []
        self.names = {}
        self.marker_ids = {}
        self.asset_fields = {}
        self._token = None
        self._restart = threading.Event()

    def restart(self):
        """请求断开并立即重连动捕。"""
        self._restart.set()

    def run(self):
        sdk_dir = util.find_sdk_dir(config.LUOMO_CANDIDATES, "LuMoSDKClient.py")
        if not sdk_dir:
            state.update(mocap_message="未找到 LuMoSDK")
            util.log("未找到 LuMoSDKPy，动捕不可用")
            return
        sys.path.insert(0, sdk_dir)
        try:
            import LuMoSDKClient as sdk
        except Exception as e:
            util.log("导入 LuMo SDK 失败:", repr(e))
            return

        while True:
            try:
                self._session(sdk)
            except Exception as e:
                util.log("动捕连接异常:", repr(e))
            finally:
                self._token = None
                state.update(mocap_ok=False, mocap_hz=0.0, mocap_message="动捕断开")
                try:
                    sdk.Close()
                except Exception:
                    pass
            if self._restart.is_set():
                self._restart.clear()
                util.log("手动重连动捕")
            else:
                time.sleep(2.0)

    def _session(self, sdk):
        sdk.Init()
        sdk.Connect(config.MOCAP_IP)
        util.log("动捕已连接 %s" % config.MOCAP_IP)
        try:
            sdk.SetDataTransformConfigure(fps=config.MOCAP_FPS, trans_marker=True,
                                          trans_rigid=True, trans_skeleton=True,
                                          up_axis=0, skeleton_bones_type=1)
        except Exception as e:
            util.log("SetDataTransformConfigure:", repr(e))

        assets = sdk.GetRequestDataList() or {}
        self._token = object()
        self._apply_assets(assets)
        # 动捕软件里增删刚体/手部工装后无需重启本服务：周期刷新资产清单
        threading.Thread(target=self._asset_loop, args=(sdk, self._token),
                         daemon=True).start()

        t_base = None
        last_t = 0.0
        last_frame_at = time.time()
        last_stat = time.time()
        count = 0
        while True:
            if self._restart.is_set():
                return
            f = sdk.ReceiveData(1)
            now = time.time()
            if f is None:
                if now - last_frame_at > 5:
                    raise RuntimeError("5 秒未收到动捕数据")
                time.sleep(0.002)
                continue
            last_frame_at = now
            ts_us = self._frame_time_us(f)
            host = self._host_time(ts_us, now)
            if t_base is None:
                t_base = ts_us
            t = (ts_us - t_base) / 1e6
            if t < last_t:
                t = last_t + 1.0 / config.MOCAP_FPS
            last_t = t

            frame = {
                "frame": int(f.FrameId),
                "t": round(t, 6),
                "host": round(host, 6),
                "ts_us": int(ts_us),
                "rigids": self._rigid_map(f),
                "hands": self._hands(f),
                "markers": self._markers(f),
            }
            state.update(last_mocap_at=now, latest_mocap=frame)
            RECORDER.enqueue_sample("mocap", frame, self.names)
            count += 1
            if now - last_stat >= 1.0:
                state.update(mocap_hz=count / (now - last_stat))
                count = 0
                last_stat = now

    def _apply_assets(self, assets):
        rigids = sorted(list(assets.get("rigidBodies") or []), key=lambda r: r.get("Id", 0))
        ids = [int(r.get("Id", 0)) for r in rigids]
        names = {int(r.get("Id", 0)): (r.get("Name") or ("Rigid%d" % int(r.get("Id", 0))))
                 for r in rigids}
        changed = ids != self.rigids or names != self.names
        self.rigids = ids
        self.names = names
        marker_ids, asset_fields = {}, {}
        for rigid in rigids:
            rid = int(rigid.get("Id", 0))
            asset_fields[rid] = sorted(rigid)
            explicit = rigid.get("MarkerIds", rigid.get("markerIds"))
            if isinstance(explicit, (list, tuple)) and len(explicit) == 3:
                try:
                    marker_ids[rid] = [int(mid) for mid in explicit]
                except (ValueError, TypeError):
                    pass
        self.marker_ids, self.asset_fields = marker_ids, asset_fields
        meta = {
            "source": "FZMotion / LuMo SDK",
            "frame_rate": config.MOCAP_FPS,
            "length_unit": "mm",
            "rotate_format": "quaternion",
            "rigid_count": len(ids),
        }
        state.update(mocap_ok=True, mocap_message="%d 个刚体" % len(ids),
                     rigids=[{"id": i, "name": names[i]} for i in ids], meta=meta)
        if changed:
            util.log("动捕对象: %d 刚体 %s" % (len(ids), [names[i] for i in ids]))

    def _asset_loop(self, sdk, token):
        while self._token is token:
            time.sleep(5.0)
            if self._token is not token:
                break
            try:
                assets = sdk.GetRequestDataList()
                if assets:
                    self._apply_assets(assets)
            except Exception:
                pass

    def _rigid_map(self, f):
        out = {}
        # 先铺满资产里所有刚体，未跟踪的也记录（track=false），保证消息完整
        for rid in self.rigids:
            out[str(rid)] = {"name": self.names.get(rid, ""), "q": None, "p": None, "track": False}
        for rb in f.rigidBodys:
            rid = int(rb.Id)
            if rb.IsTrack:
                out[str(rid)] = {
                    "name": self.names.get(rid, ""),
                    "q": [round(float(rb.qx), 5), round(float(rb.qy), 5),
                          round(float(rb.qz), 5), round(float(rb.qw), 5)],
                    "p": [round(float(rb.X), 3), round(float(rb.Y), 3), round(float(rb.Z), 3)],
                    "track": True,
                }
            else:
                out[str(rid)] = {"name": self.names.get(rid, ""), "q": None, "p": None, "track": False}
        # Prefer explicit asset IDs / rigid-owned markers to the legacy ID convention.
        linked = {}
        for rid, ids in self.marker_ids.items():
            if str(rid) in out:
                for index, mid in enumerate(ids):
                    linked[mid] = (rid, index)
        raw_ids = [int(m.Id) for m in f.markers]
        for rb in f.rigidBodys:
            rid = int(rb.Id)
            nested = getattr(rb, "markers", getattr(rb, "Markers", None))
            if nested is None:
                continue
            if len(nested) != 3:
                continue
            target = out[str(rid)]
            target["markers"] = [self._marker_position(m) for m in nested]
            target["marker_ids"] = [int(m.Id) if hasattr(m, "Id") else None for m in nested]
            target["marker_source"] = "rigid-owned-markers"
            for index, mid in enumerate(target["marker_ids"]):
                if mid is not None:
                    linked[mid] = (rid, index)
        for m in f.markers:
            mid = int(m.Id)
            rid, k = linked.get(mid, divmod(mid - 20000, 100))
            owner = getattr(m, "RigidBodyId", getattr(m, "rigidBodyId", None))
            index = getattr(m, "MarkerIndex", getattr(m, "markerIndex", None))
            if owner is not None and index is not None:
                rid, k = int(owner), int(index)
            # 只挂到真实存在的刚体上，避免 Marker 编号产生伪刚体条目
            if k < 0 or k > 2 or str(rid) not in out:
                continue
            slot = out[str(rid)]
            position = self._marker_position(m)
            slot.setdefault("markers", [None, None, None])[k] = position
            if display_only(slot.get("name")):
                slot.setdefault("marker_ids", [None, None, None])[k] = mid
                slot["marker_source"] = ("explicit-owner" if owner is not None and index is not None
                                         else "explicit-marker-ids" if mid in linked else "legacy-encoded-id")
        for rigid in out.values():
            rigid["display_only"] = display_only(rigid.get("name"))
        for rid, rigid in out.items():
            if rigid["display_only"]:
                sdk_rigid = next((rb for rb in f.rigidBodys if str(rb.Id) == rid), None)
                rigid["marker_diagnostics"] = {"raw_count": len(raw_ids), "raw_ids": raw_ids[:12],
                    "source": rigid.get("marker_source", "unassociated"),
                    "asset_fields": self.asset_fields.get(int(rid), []),
                    "rigid_fields": sorted(getattr(sdk_rigid, "__dict__", {})),
                    "marker_fields": sorted(getattr(f.markers[0], "__dict__", {})) if len(f.markers) else []}
        return out

    @staticmethod
    def _marker_position(marker):
        if not bool(getattr(marker, "IsTrack", True)):
            return None
        try:
            point = [float(marker.X), float(marker.Y), float(marker.Z)]
        except (AttributeError, TypeError, ValueError):
            if not isinstance(marker, (list, tuple)) or len(marker) != 3:
                return None
            try:
                point = [float(value) for value in marker]
            except (TypeError, ValueError):
                return None
        return [round(value, 3) for value in point] if all(math.isfinite(value) for value in point) else None

    @staticmethod
    def _markers(f):
        """全部光学 Marker：[[id, x, y, z], ...]，不做名称映射，保证原始数据完整落盘。"""
        out = []
        for m in f.markers:
            out.append([int(m.Id), round(float(m.X), 3),
                        round(float(m.Y), 3), round(float(m.Z), 3)])
        return out

    @staticmethod
    def _hands(f):
        """全部手部消息：skeleton / customSkeleton（左右手）/ robots（灵巧手部件）。"""
        def bone(b):
            item = {
                "id": int(b.Id),
                "name": b.Name or "",
                "p": [round(float(b.X), 3), round(float(b.Y), 3), round(float(b.Z), 3)],
                "q": [round(float(b.qx), 5), round(float(b.qy), 5),
                      round(float(b.qz), 5), round(float(b.qw), 5)],
            }
            conf = float(getattr(b, "Confidence", 0.0) or 0.0)
            if hasattr(b, "Confidence"):
                item["confidence"] = round(conf, 3)
            if hasattr(b, "IsTrack"):
                item["track"] = bool(b.IsTrack)
            return item

        out = []
        for sk in getattr(f, "skeletons", []) or []:
            motors, hand_motors = {}, {}
            try:
                motors = {str(k): round(float(v), 2) for k, v in (sk.MotorAngle or {}).items()}
            except Exception:
                pass
            try:
                hand_motors = {str(k): round(float(v), 2)
                               for k, v in (sk.handMortorAngle or {}).items()}
            except Exception:
                pass
            out.append({
                "key": "sk%d" % int(sk.Id),
                "kind": "skeleton",
                "id": int(sk.Id),
                "name": sk.Name or ("骨骼 %d" % int(sk.Id)),
                "track": bool(sk.IsTrack),
                "robot": getattr(sk, "RobotName", "") or "",
                "hand_type": getattr(sk, "handTypeName", "") or "",
                "bones": [bone(b) for b in getattr(sk, "skeletonBones", []) or []],
                "motors": motors,
                "hand_motors": hand_motors,
            })
        # FZMotion「灵巧手创建」的手部：customSkeleton（左手 / 右手）
        for cs in getattr(f, "customSkeleton", []) or []:
            out.append({
                "key": "cs%d" % int(cs.Id),
                "kind": "custom",
                "id": int(cs.Id),
                "name": cs.Name or ("手部 %d" % int(cs.Id)),
                "track": True,
                "robot": "",
                "hand_type": "自定义骨骼 type=%d" % int(getattr(cs, "Type", 0)),
                "bones": [bone(b) for b in getattr(cs, "customSkeletonBones", []) or []],
                "motors": {},
                "hand_motors": {},
            })
        # 灵巧手机器人：每个部件是一个刚体
        for rb in getattr(f, "robots", []) or []:
            bones = []
            motors = {}
            for name, part in (rb.Parts or {}).items():
                bones.append(bone(part))
                motors[str(name)] = 1 if part.IsTrack else 0
            out.append({
                "key": "rb%d" % int(rb.Id),
                "kind": "robot",
                "id": int(rb.Id),
                "name": rb.Name or ("灵巧手 %d" % int(rb.Id)),
                "track": bool(rb.Track),
                "robot": rb.Name or "",
                "hand_type": "灵巧手 type=%d" % int(getattr(rb, "Type", 0)),
                "bones": bones,
                "motors": motors,
                "hand_motors": {},
            })
        return out

    @staticmethod
    def _frame_time_us(f):
        ts = int(getattr(f, "uBroadcastTime", 0) or 0)
        return ts if ts > 0 else int(time.time() * 1e6)

    def _host_time(self, ts_us, now):
        """把设备时间戳换成主机时钟：取 (接收时间 - 设备时间) 的最小值作为偏移。"""
        self.offsets.append(now - ts_us / 1e6)
        if self.offset is None or len(self.offsets) < 8:
            self.offset = min(self.offsets)
        else:
            self.offset = min(self.offsets)
        return ts_us / 1e6 + self.offset
