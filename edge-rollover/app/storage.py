# -*- coding: utf-8 -*-
"""文件存储层。

三个等容量“分区”，每个分区是一个目录（容器里通常是挂载的 loop 镜像）：

    <mount>/recordings/<rid>.bin   正常录像文件
    <mount>/staging/<rid>.part     回收搬移时的临时文件（完整后 rename 成 moved）
    <mount>/moved/<rid>.bin        搬入的留存片段

容量限制由应用按元数据记账强制执行（df 对 loop 镜像同样可用，
但记账方式在目录降级模式下也保持一致）。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from typing import Optional

from . import compression
from .config import Config

CHUNK = 1024 * 1024  # 1 MiB

# ---- 故障注入（仅 ENABLE_TEST_HOOKS=1 时生效）----
# move_fail_after: 本次回收累计搬移写入多少字节后抛 IOError
#                  （跨文件累计，可精确模拟“第二个文件搬到一半失败”）
_FAIL_FLAGS = {"move_fail_after": None}
_MOVE_BYTES = 0  # 全局累计：一次回收周期内所有 copy_with_verify 的写入量


def configure_failure(move_fail_after: Optional[int] = None) -> None:
    _FAIL_FLAGS["move_fail_after"] = move_fail_after


def failure_config() -> dict:
    return dict(_FAIL_FLAGS)


def reset_failure() -> None:
    global _MOVE_BYTES
    _FAIL_FLAGS["move_fail_after"] = None
    _MOVE_BYTES = 0


def reset_move_counter() -> None:
    """每次回收开始时调用，让故障阈值按本轮累计字节计算。"""
    global _MOVE_BYTES
    _MOVE_BYTES = 0


def rec_path(mount_path: str, rid: str) -> str:
    return os.path.join(mount_path, "recordings", f"{rid}.bin")


def staging_path(mount_path: str, rid: str, source_id: str = "") -> str:
    # 按回收源分区隔离，清理某分区的失败残留时不会波及其他批次
    if source_id:
        d = os.path.join(mount_path, "staging", source_id)
        return os.path.join(d, f"{rid}.part")
    return os.path.join(mount_path, "staging", f"{rid}.part")


def moved_path(mount_path: str, rid: str) -> str:
    return os.path.join(mount_path, "moved", f"{rid}.bin")


def relpath_for(rid: str, bucket: str) -> str:
    return f"{bucket}/{rid}.bin"


def abs_path(mount_path: str, relpath: str) -> str:
    return os.path.join(mount_path, relpath)


def ensure_partition_dirs(mount_path: str) -> None:
    for sub in ("recordings", "staging", "moved"):
        os.makedirs(os.path.join(mount_path, sub), exist_ok=True)


def ensure_spool_dir() -> str:
    """上传暂存目录：位于三个分区之外，不计入分区容量。"""
    d = Config.SPOOL_DIR
    os.makedirs(d, exist_ok=True)
    return d


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(CHUNK)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def spool_upload(stream, declared_size: int, declared_sha256: Optional[str]
                 ) -> tuple[str, int, str]:
    """流式把上传内容落到暂存目录，回读校验大小与 sha256。

    返回 (spool_path, size, sha256)。调用方结束后必须调用 remove_spool 清理。
    """
    spool_dir = ensure_spool_dir()
    fd, spool_path = tempfile.mkstemp(prefix="up-", suffix=".spool", dir=spool_dir)
    h = hashlib.sha256()
    size = 0
    try:
        with os.fdopen(fd, "wb") as out:
            while True:
                buf = stream.read(CHUNK)
                if not buf:
                    break
                out.write(buf)
                h.update(buf)
                size += len(buf)
        digest = h.hexdigest()
        if declared_size is not None and size != declared_size:
            raise IOError(f"上传大小不符: 声明 {declared_size}，实得 {size}")
        if declared_sha256 and digest != declared_sha256:
            raise IOError("上传 sha256 校验失败")
        if sha256_file(spool_path) != digest:
            raise IOError("暂存落盘后回读校验失败")
        return spool_path, size, digest
    except BaseException:
        remove_spool(spool_path)
        raise


def remove_spool(spool_path: str) -> None:
    try:
        if spool_path and os.path.exists(spool_path):
            os.remove(spool_path)
    except OSError:
        pass


def commit_upload(spool_path: str, mount_path: str, rid: str,
                  original_size: int, original_sha256: str
                  ) -> tuple[str, int, str, str, str]:
    """对暂存的原录像做分块无损压缩，决定入库形态并原子落到分区。

    规则：
    - 压缩后容器严格小于原文件才采用压缩（格式 erv1），否则原样保存（raw）；
    - 压缩容器必须通过全量解压回读（还原字节的 sha256 == 原 sha256）；
    - 最终只在分区上保留一个文件，临时文件全部清理。

    返回 (relpath, stored_size, storage_format, stored_sha256, original_size)。
    """
    ensure_partition_dirs(mount_path)
    final = rec_path(mount_path, rid)
    comp_tmp = final + ".compressing"
    try:
        comp_size, comp_digest = None, None
        try:
            _orig, comp_size, comp_digest = compression.compress_file(
                spool_path, comp_tmp,
                Config.COMPRESSION_BLOCK_SIZE, Config.COMPRESSION_LEVEL
            )
            # 解压回读必须逐字节还原原录像
            compression.verify_container(comp_tmp, original_size, original_sha256)
        except compression.CompressionError as exc:
            # 压缩容器自身损坏：不当作“原样保存”的理由，直接失败，避免落半截文件
            raise IOError(f"分块压缩校验失败: {exc}") from exc

        if comp_size is not None and comp_size < original_size:
            # 压缩后更小才采用
            os.replace(comp_tmp, final)
            fmt = compression.FORMAT_ERV1
            stored_size, stored_digest = comp_size, comp_digest
        else:
            # 压缩没有收益：丢弃容器，原样保存原录像
            if os.path.exists(comp_tmp):
                os.remove(comp_tmp)
            shutil.copyfile(spool_path, final)
            if os.path.getsize(final) != original_size:
                raise IOError("原样保存后大小不符")
            if sha256_file(final) != original_sha256:
                raise IOError("原样保存后回读校验失败")
            fmt = compression.FORMAT_RAW
            stored_size, stored_digest = original_size, original_sha256

        return relpath_for(rid, "recordings"), stored_size, fmt, stored_digest, \
            original_size
    except BaseException:
        for p in (comp_tmp, final):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        raise


def remove_committed(mount_path: str, relpath: str) -> None:
    """容量复核拒绝时删除已落盘文件。"""
    p = abs_path(mount_path, relpath)
    try:
        if os.path.isfile(p):
            os.remove(p)
    except OSError:
        pass


def copy_with_verify(src: str, dst_tmp: str, expected_size: int,
                     expected_sha256: str, counter: Optional[list] = None) -> None:
    """分块复制到 .part 临时文件，模拟故障可在写入中途触发。

    成功后调用方负责 rename；任何异常都由调用方清理 dst_tmp。
    整个过程不动 src，保证原目录和原录像一直可用。
    """
    global _MOVE_BYTES
    fail_after = _FAIL_FLAGS.get("move_fail_after")
    written = 0
    h = hashlib.sha256()
    os.makedirs(os.path.dirname(dst_tmp), exist_ok=True)
    with open(src, "rb") as fin, open(dst_tmp, "wb") as fout:
        while True:
            buf = fin.read(CHUNK)
            if not buf:
                break
            fout.write(buf)
            fout.flush()
            os.fsync(fout.fileno())
            h.update(buf)
            written += len(buf)
            _MOVE_BYTES += len(buf)
            if counter is not None:
                counter[0] = written
            if fail_after is not None and _MOVE_BYTES >= fail_after:
                raise IOError(
                    f"故障注入: 累计搬移 {_MOVE_BYTES} 字节后写入失败"
                )
    if written != expected_size:
        raise IOError(f"搬移大小不符: 期望 {expected_size}，实写 {written}")
    if h.hexdigest() != expected_sha256:
        raise IOError("搬移后哈希校验失败（临时文件内容损坏）")


def commit_moved_file(mount_path: str, rid: str, source_id: str = "") -> str:
    """staging/.../<rid>.part 完整且校验通过后，原子 rename 到 moved/<rid>.bin。"""
    tmp = staging_path(mount_path, rid, source_id)
    final = moved_path(mount_path, rid)
    os.makedirs(os.path.dirname(final), exist_ok=True)
    os.replace(tmp, final)
    return relpath_for(rid, "moved")


def cleanup_staging(mount_path: str, source_id: str = "") -> int:
    """清理搬移残留（.part），返回清理文件数。

    指定 source_id 时只清理该回收批次的隔离目录；
    不传则清理全部 staging（兜底用）。
    """
    sroot = os.path.join(mount_path, "staging")
    if not os.path.isdir(sroot):
        return 0
    removed = 0
    if source_id:
        sdir = os.path.join(sroot, source_id)
        if not os.path.isdir(sdir):
            return 0
        for name in os.listdir(sdir):
            p = os.path.join(sdir, name)
            if name.endswith(".part") and os.path.isfile(p):
                try:
                    os.remove(p)
                    removed += 1
                except OSError:
                    pass
        try:
            # 空目录一并删掉
            os.rmdir(sdir)
        except OSError:
            pass
        return removed
    for root, _dirs, files in os.walk(sroot):
        for name in files:
            if name.endswith(".part"):
                try:
                    os.remove(os.path.join(root, name))
                    removed += 1
                except OSError:
                    pass
    return removed


def wipe_partition(mount_path: str) -> None:
    """清空分区上的全部数据（仅允许在无活动下载时由业务层调用）。"""
    for sub in ("recordings", "staging", "moved"):
        d = os.path.join(mount_path, sub)
        if os.path.isdir(d):
            shutil.rmtree(d)
    ensure_partition_dirs(mount_path)


def free_bytes(mount_path: str, capacity: int) -> int:
    """按元数据记账的剩余容量（同时参考文件系统真实剩余空间，取较小值）。

    目录扫描递归覆盖 staging 下按源分区隔离的嵌套目录与各类临时文件。
    """
    used = 0
    for sub in ("recordings", "staging", "moved"):
        d = os.path.join(mount_path, sub)
        if not os.path.isdir(d):
            continue
        for root, _dirs, files in os.walk(d):
            for name in files:
                p = os.path.join(root, name)
                if os.path.isfile(p):
                    used += os.path.getsize(p)
    st = os.statvfs(mount_path)
    fs_free = st.f_bavail * st.f_frsize
    return max(0, min(capacity - used, fs_free))
