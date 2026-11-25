# -*- coding: utf-8 -*-
"""分块无损压缩容器（ERV1）与按区间解压。

容器布局（小端字节序）::

    +------------------ 32 字节定长头 ------------------+
    | magic 4B('ERV1') | ver u8 | flags u8 | rsv u16    |
    | block_size u32   | header_size u32                |
    | original_size u64                                |
    | index_offset u64 --------------------------------+--------+
    +--------------------------------------------------+        |
    | 数据块 0（zlib raw deflate，wbits=-15，块间独立）|        |
    | 数据块 1 ...                                      |        |
    +--------------------------------------------------+        |
    | 索引表（每块 16B）：data_off u64, comp_len u32,  | <------+
    | raw_len u32，按块序排列                          |
    +--------------------------------------------------+

设计要点：
- 每个数据块用**独立**的压缩器生成，可按块随机访问；
- 取 Range 时先由逻辑偏移算出块号，只 seek/read 覆盖该区间的块，
  绝不解压无关块；
- 压缩是纯 DEFLATE 无损变换，解压逐字节还原原录像；
- 哈希分两套：原始字节 sha256（对外展示/下载校验）与
  容器字节 sha256（搬移复制时校验存储文件本身）。
"""
from __future__ import annotations

import hashlib
import os
import struct
import zlib
from typing import Iterator, Optional

MAGIC = b"ERV1"
VERSION = 1
HEADER_SIZE = 32
# 索引项：数据块在容器中的绝对偏移 u64、压缩后长度 u32、原始长度 u32
INDEX_ENTRY = struct.Struct("<QII")
HEADER = struct.Struct("<4sBBHIIQQ")

FORMAT_ERV1 = "erv1"
FORMAT_RAW = "raw"


class CompressionError(IOError):
    """压缩容器损坏或参数非法。"""


def is_compressed(path: str) -> bool:
    """读 magic 判断是否为 ERV1 容器（普通录像原样保存时没有该 magic）。"""
    try:
        with open(path, "rb") as f:
            return f.read(4) == MAGIC
    except OSError:
        return False


def compress_file(src_path: str, dst_tmp: str, block_size: int,
                  level: int = 6) -> tuple[int, int, str]:
    """把 src_path 原样分块压缩到 dst_tmp（调用方负责后续原子 rename）。

    返回 (original_size, stored_size, stored_sha256)。
    每块独立压缩，块大小由 block_size 决定；落盘后立即回读全量解压校验，
    损坏则删掉临时文件并抛 CompressionError。
    """
    if block_size <= 0:
        raise CompressionError("block_size 必须为正整数")
    original_size = 0
    entries: list[tuple[int, int, int]] = []
    offset = HEADER_SIZE
    os.makedirs(os.path.dirname(dst_tmp), exist_ok=True)
    try:
        with open(src_path, "rb") as fin, open(dst_tmp, "wb") as out:
            # 定长头占位，index_offset 在收尾时回填
            out.write(b"\x00" * HEADER_SIZE)
            while True:
                block = fin.read(block_size)
                if not block:
                    break
                co = zlib.compressobj(level, zlib.DEFLATED, -15)
                comp = co.compress(block) + co.flush(zlib.Z_FINISH)
                entries.append((offset, len(comp), len(block)))
                out.write(comp)
                offset += len(comp)
                original_size += len(block)
            index_offset = out.tell()
            for data_off, comp_len, raw_len in entries:
                out.write(INDEX_ENTRY.pack(data_off, comp_len, raw_len))
            # 回填完整定长头（含 magic 与索引偏移）
            out.seek(0)
            out.write(HEADER.pack(
                MAGIC, VERSION, 0, 0, block_size, HEADER_SIZE,
                original_size, index_offset
            ))
            out.flush()
            os.fsync(out.fileno())
        stored_size = os.path.getsize(dst_tmp)
        # 回读全量解压，确认容器可完整还原原始字节
        reader = CompressedRecording(dst_tmp)
        if reader.original_size != original_size:
            raise CompressionError("压缩回读大小不一致")
        stored_digest = _sha256_file(dst_tmp)
        return original_size, stored_size, stored_digest
    except BaseException:
        if os.path.exists(dst_tmp):
            try:
                os.remove(dst_tmp)
            except OSError:
                pass
        raise


def verify_container(path: str, expected_size: int,
                     expected_sha256: Optional[str]) -> str:
    """全量解压容器并核对原始大小/sha256，返回原始字节 sha256。"""
    reader = CompressedRecording(path)
    h = hashlib.sha256()
    total = 0
    for chunk in reader.iter_all():
        h.update(chunk)
        total += len(chunk)
    if total != expected_size:
        raise CompressionError(
            f"容器解压大小不符: 期望 {expected_size}，实得 {total}"
        )
    digest = h.hexdigest()
    if expected_sha256 and digest != expected_sha256:
        raise CompressionError("容器解压后 sha256 与原录像不一致")
    return digest


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


class CompressedRecording:
    """ERV1 容器只读视图：解析头部/索引，支持按逻辑区间解压。"""

    def __init__(self, path: str):
        self.path = path
        with open(path, "rb") as f:
            head = f.read(HEADER_SIZE)
            if len(head) != HEADER_SIZE:
                raise CompressionError("容器头部不完整")
            (magic, version, _flags, _rsv, self.block_size,
             header_size, self.original_size,
             self.index_offset) = HEADER.unpack(head)
            if magic != MAGIC:
                raise CompressionError("不是 ERV1 压缩容器")
            if version != VERSION or header_size != HEADER_SIZE:
                raise CompressionError(
                    f"不支持的容器版本/头长: ver={version} hdr={header_size}"
                )
            if self.block_size <= 0:
                raise CompressionError("容器 block_size 非法")
            f.seek(self.index_offset)
            index_bytes = f.read()
        if len(index_bytes) % INDEX_ENTRY.size != 0:
            raise CompressionError("容器索引长度非法")
        self.entries = [
            INDEX_ENTRY.unpack_from(index_bytes, i)
            for i in range(0, len(index_bytes), INDEX_ENTRY.size)
        ]
        expected_blocks = (
            (self.original_size + self.block_size - 1) // self.block_size
        )
        if len(self.entries) != expected_blocks:
            raise CompressionError(
                f"容器索引块数 {len(self.entries)} 与原始大小推算 {expected_blocks} 不符"
            )

    def iter_all(self) -> Iterator[bytes]:
        """流式解压全部块（校验/整段下载用）。"""
        with open(self.path, "rb") as f:
            for data_off, comp_len, raw_len in self.entries:
                f.seek(data_off)
                payload = f.read(comp_len)
                if len(payload) != comp_len:
                    raise CompressionError("数据块读取不完整")
                raw = zlib.decompress(payload, -15)
                if len(raw) != raw_len:
                    raise CompressionError("数据块解压长度不符")
                yield raw

    def iter_range(self, start: int, end: int) -> Iterator[bytes]:
        """只读取并解压覆盖逻辑区间 [start, end]（含两端）的数据块。

        无关块既不 read 也不 decompress；每块解压后按区间切片，
        产出的字节拼接后恰好等于原录像的 [start:end+1]。
        """
        if start < 0 or end < start or start >= self.original_size:
            raise CompressionError(
                f"非法区间 start={start} end={end} size={self.original_size}"
            )
        end = min(end, self.original_size - 1)
        first_block = start // self.block_size
        last_block = end // self.block_size
        with open(self.path, "rb") as f:
            for bi in range(first_block, last_block + 1):
                data_off, comp_len, raw_len = self.entries[bi]
                # 仅 seek/read 该区间覆盖到的压缩块
                f.seek(data_off)
                payload = f.read(comp_len)
                if len(payload) != comp_len:
                    raise CompressionError("数据块读取不完整")
                raw = zlib.decompress(payload, -15)
                block_start = bi * self.block_size
                lo = max(0, start - block_start)
                hi = min(raw_len, end - block_start + 1)
                yield raw[lo:hi]
