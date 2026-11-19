# -*- coding: utf-8 -*-
"""MJPEG AVI 写入器：把逐帧 JPEG 直接封装成标准 AVI（VLC / 系统播放器可播）。

只依赖标准库；写入完成后回填 RIFF/movi 长度并生成 idx1 索引。
"""
import struct


def _chunk(tag, payload):
    pad = b"\x00" if len(payload) % 2 else b""
    return tag + struct.pack("<I", len(payload)) + payload + pad


def _list(tag, *chunks):
    body = b"".join(chunks)
    return b"LIST" + struct.pack("<I", 4 + len(body)) + tag + body


class MjpegAviWriter(object):
    def __init__(self, path, width, height, fps=30):
        self.path = path
        self.width = int(width)
        self.height = int(height)
        self.fps = float(fps)
        self.frames = 0
        self.max_frame = 0
        self.entries = []
        self.f = open(path, "wb", buffering=1024 * 1024)
        self.header_len = len(self._header(0, 0, 0))
        self.f.write(self._header(0, 0, 0))
        # movi 容器头单独写一次，结束时回填长度
        self.movi_pos = self.f.tell()
        self.f.write(b"LIST" + struct.pack("<I", 0) + b"movi")
        self.data_pos = self.f.tell()
        self.movi_data_offset = self.data_pos

    def _header(self, nframes, max_frame, riff_size):
        fps = max(1.0, self.fps)
        usec = int(round(1e6 / fps))

        avih = struct.pack(
            "<14I",
            usec,                          # dwMicroSecPerFrame
            int(max_frame * fps) or 1,     # dwMaxBytesPerSec
            0,                             # dwPaddingGranularity
            0x10,                          # dwFlags: AVIF_HASINDEX
            nframes,                       # dwTotalFrames
            0,                             # dwInitialFrames
            1,                             # dwStreams
            max_frame or 1,                # dwSuggestedBufferSize
            self.width, self.height,
            0, 0, 0, 0)                    # reserved

        strh = struct.pack(
            "<4s4sIHHIIIIIIIIhhhh",
            b"vids", b"MJPG",
            0, 0, 0, 0,
            1, int(round(fps)),            # dwScale / dwRate
            0, nframes,                    # dwStart / dwLength
            max_frame or 1,                # dwSuggestedBufferSize
            0xFFFFFFFF,                    # dwQuality
            0,                             # dwSampleSize
            0, 0, self.width, self.height)  # rcFrame

        strf = struct.pack(
            "<IiiHH4sIiiII",
            40, self.width, self.height, 1, 24, b"MJPG",
            self.width * self.height * 3, 0, 0, 0, 0)

        # 容器长度按实际写出的字节数计算，避免手算偏移出错
        strl = _list(b"strl", _chunk(b"strh", strh), _chunk(b"strf", strf))
        hdrl = _list(b"hdrl", _chunk(b"avih", avih), strl)
        return b"RIFF" + struct.pack("<I", riff_size) + b"AVI " + hdrl

    def write(self, jpeg):
        off = self.f.tell() - self.data_pos
        self.f.write(b"00dc" + struct.pack("<I", len(jpeg)))
        self.f.write(jpeg)
        if len(jpeg) % 2:
            self.f.write(b"\x00")
        self.entries.append((off, len(jpeg)))
        self.frames += 1
        if len(jpeg) > self.max_frame:
            self.max_frame = len(jpeg)

    def close(self):
        if self.f is None:
            return
        movi_data_len = self.f.tell() - self.data_pos
        idx_parts = [b"idx1" + struct.pack("<I", 16 * self.frames)]
        for off, size in self.entries:
            idx_parts.append(b"00dc" + struct.pack("<III", 0x10, off, size))
        self.f.write(b"".join(idx_parts))
        total = self.f.tell()
        # RIFF 尺寸 = 文件总长 - 8；movi 尺寸 = 4 + 数据长度
        self.f.seek(0)
        self.f.write(self._header(self.frames, self.max_frame, total - 8))
        self.f.seek(self.movi_pos + 4)
        self.f.write(struct.pack("<I", 4 + movi_data_len))
        self.f.truncate(total)
        self.f.flush()
        self.f.close()
        self.f = None
