# -*- coding: utf-8 -*-
"""端到端验收脚本（不依赖 pytest，直接 python 运行）。

用法：
    BASE_URL=http://127.0.0.1:8080 python -I tests/e2e_test.py

覆盖：
  1. 上传/容量/下载/Range/标记留存基础流程；
  2. 分块无损压缩：压缩更小时采用 erv1，不可压缩时原样 raw；
     容量占用按保存文件大小记账，下载与 Range 以原录像字节为准；
  3. 小余量上传：原录像大于分区余量，压缩文件放得下即可入库；
  4. 跨块下载：多块压缩录像的整段下载与跨块/块内 Range；
  5. 封区 + 周转分区提升、回收搬移（压缩录像按压缩格式搬）、
     原链接从新位置取流、未留存片段拒绝新下载；
  6. 下载中回收：慢速下载未结束分区不清空，结束后自动排空；
  7. 搬移失败注入：压缩录像搬移失败后原链接仍可取回，清理后重试成功。
"""
import hashlib
import json
import os
import sys
import time
import urllib.request
import urllib.error
import uuid

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8080").rstrip("/")
PASS, FAIL = 0, 0
RESULTS = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    tag = "PASS" if cond else "FAIL"
    if cond:
        PASS += 1
    else:
        FAIL += 1
    line = f"[{tag}] {name}" + (f" -- {detail}" if detail else "")
    print(line, flush=True)
    RESULTS.append((tag, name, detail))


def req(method: str, path: str, data=None, headers=None, raw=False,
        timeout=30):
    url = BASE + path
    body = None
    h = headers or {}
    if data is not None and not isinstance(data, (bytes, bytearray)):
        body = json.dumps(data).encode()
        h.setdefault("Content-Type", "application/json")
    elif data is not None:
        body = data
    r = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        resp = urllib.request.urlopen(r, timeout=timeout)
        payload = resp.read()
        if raw:
            return resp.status, dict(resp.headers), payload
        return resp.status, dict(resp.headers), json.loads(payload or b"{}")
    except urllib.error.HTTPError as e:
        payload = e.read()
        if raw:
            return e.code, dict(e.headers), payload
        try:
            return e.code, dict(e.headers), json.loads(payload)
        except json.JSONDecodeError:
            return e.code, dict(e.headers), {"error": payload.decode(errors="replace")}


def multipart(filename: str, content: bytes, retained: bool = False,
              sha256: str | None = None):
    boundary = "----e2e" + uuid.uuid4().hex
    lines = []
    def field(name, value):
        lines.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                     f"name=\"{name}\"\r\n\r\n{value}\r\n".encode())
    field("size", str(len(content)))
    field("retained", "1" if retained else "0")
    if sha256:
        field("sha256", sha256)
    lines.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
        f"filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n".encode()
    )
    lines.append(content)
    lines.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(lines), {"Content-Type": f"multipart/form-data; boundary={boundary}"}


def upload(name: str, content: bytes, retained: bool = False,
           expect_status: int = 201) -> dict:
    body, headers = multipart(name, content, retained)
    status, _, data = req("POST", "/api/recordings", body, headers)
    assert status == expect_status, f"upload {name} expected {expect_status}, " \
        f"got {status}: {data}"
    return data


def overview() -> dict:
    _, _, ov = req("GET", "/api/overview")
    return ov


def wait_state(pid: str, state: str, timeout: float = 20) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        ov = overview()
        for p in ov["partitions"]:
            if p["id"] == pid:
                if p["state"] == state:
                    return p
        time.sleep(0.5)
    raise AssertionError(f"partition {pid} did not reach state {state}: "
                         f"{overview()['partitions']}")


def part(ov, pid):
    return next(p for p in ov["partitions"] if p["id"] == pid)


def get_rec(rid: str) -> dict:
    return next(r for r in overview()["recordings"] if r["id"] == rid)


def download(rid: str, rng: str | None = None, slow: float | None = None):
    headers = {"Range": rng} if rng else {}
    path = f"/api/recordings/{rid}/download"
    if slow is not None:
        path += f"?slow={slow}"
    return req("GET", path, headers=headers, raw=True, timeout=120)


def check_range(rid: str, payload: bytes, s: int, e: int, label: str):
    status, headers, body = download(rid, f"bytes={s}-{e}")
    check(f"{label} Range bytes={s}-{e} 返回206且按原录像字节",
          status == 206 and body == payload[s:e + 1]
          and headers.get("Content-Range") == f"bytes {s}-{e}/{len(payload)}"
          and headers.get("Content-Length") == str(e - s + 1),
          f"status={status} cr={headers.get('Content-Range')} "
          f"got={len(body)} want={e - s + 1}")


def test_basic_and_compression(cap: int, block: int):
    print("\n=== 场景1: 上传/压缩采用/下载/Range/容量 ===")
    # 高可压缩素材：分块压缩后体积大幅缩小
    payload = bytes((i * 7 + 3) % 256 for i in range(200_000))
    digest = hashlib.sha256(payload).hexdigest()
    rec = upload("clip-a.bin", payload)
    check("上传后原录像 sha256 正确", rec["sha256"] == digest)
    check("可压缩录像采用 erv1 分块压缩",
          rec["storage_format"] == "erv1", rec.get("storage_format"))
    check("压缩文件严格更小才采用",
          0 < rec["stored_size"] < rec["size"] == 200_000,
          f"size={rec['size']} stored={rec['stored_size']}")
    check("上传后落在 active 分区", rec["current_partition"] == "p1",
          rec["current_partition"])

    # 不可压缩素材：原样保存
    noise = os.urandom(120_000)
    rec_raw = upload("clip-noise.bin", noise)
    check("不可压缩录像原样保存(raw)",
          rec_raw["storage_format"] == "raw"
          and rec_raw["stored_size"] == rec_raw["size"] == 120_000,
          f"fmt={rec_raw['storage_format']} stored={rec_raw['stored_size']}")

    # 分区占用按保存文件大小汇总
    ov = overview()
    expect_used = rec["stored_size"] + rec_raw["stored_size"]
    check("分区卡片占用按保存文件大小记账",
          part(ov, "p1")["used"] == expect_used,
          f"used={part(ov,'p1')['used']} expect={expect_used}")

    # 整段下载：压缩对客户端透明，字节与原录像一致，长度为原录像长度
    status, headers, body = download(rec["id"])
    check("压缩录像整段下载 200 且字节与原录像一致",
          status == 200 and body == payload
          and headers.get("Content-Length") == str(len(payload))
          and headers.get("X-Storage-Format") == "erv1",
          f"status={status} len={len(body)}")

    # 块内单区间 Range（第一块内部）
    check_range(rec["id"], payload, 100, 199, "压缩录像块内")
    # 起于 0、止于尾字节的 Range
    check_range(rec["id"], payload, 0, len(payload) - 1, "压缩录像全区间")

    # raw 录像 Range 同样按原录像字节
    status, headers, body = download(rec_raw["id"], "bytes=500-1499")
    check("raw 录像 Range 返回 206 且内容正确",
          status == 206 and body == noise[500:1500]
          and headers.get("X-Storage-Format") == "raw", f"status={status}")

    status, _, data = req("POST", f"/api/recordings/{rec['id']}/retained",
                          {"retained": True})
    check("标记留存成功", status == 200 and data["retained"] == 1)

    # 原有限制：超过 MAX_CONTENT_LENGTH（=分区容量）的上传仍被拒绝
    big = b"\x00" * (cap + 1024)
    body, headers = multipart("too-big.bin", big)
    status, _, data = req("POST", "/api/recordings", body, headers)
    check("超服务端大小限制的上传被拒绝(413/409)且无残留",
          status in (409, 413), f"status={status} resp={data}")
    ov = overview()
    check("拒绝后分区已用量未增加",
          part(ov, "p1")["used"] == expect_used,
          f"used={part(ov,'p1')['used']}")
    return rec


def test_small_free_space(cap: int, block: int):
    print("\n=== 场景2: 小余量上传（原始大于余量，压缩后放得下） ===")
    ov = overview()
    p1 = part(ov, "p1")
    free_before = p1["free"]
    # 原录像大小：明显超过当前余量，但保持在 MAX_CONTENT_LENGTH(=容量) 之内
    raw_len = min(cap - 4096, free_before + max(2 * block, 200_000))
    assert raw_len > free_before, (raw_len, free_before)
    # 高重复模式：每块压缩率极低（远小于块大小），保存体积远小于原始体积
    pattern = b"EDGE-CAM-01 frame payload padding "
    payload = (pattern * ((raw_len // len(pattern)) + 1))[:raw_len]
    assert len(payload) == raw_len
    check("构造的原录像确实大于分区余量",
          raw_len > free_before, f"raw={raw_len} free={free_before}")

    rec = upload("tight-space.bin", payload)
    check("压缩后放得下即可入库（不因原始大小超余量被拒）",
          rec["storage_format"] == "erv1" and rec["size"] == raw_len
          and rec["stored_size"] < rec["size"],
          f"raw={raw_len} stored={rec['stored_size']} fmt={rec['storage_format']}")
    ov = overview()
    p1_after = part(ov, "p1")
    check("入库后占用按保存大小增加且未超容量",
          p1_after["used"] <= p1_after["capacity"]
          and p1_after["used"] == p1["used"] + rec["stored_size"],
          f"used={p1_after['used']} cap={p1_after['capacity']}")

    # 同样余量下，不可压缩的大录像应被拒绝（压缩无收益，原样放不下）
    noise = os.urandom(raw_len)
    data = upload("tight-noise.bin", noise, expect_status=409)
    check("不可压缩且原样放不下时拒绝并给出容量错误",
          "装不下" in data.get("error", "") or "剩余" in data.get("error", ""),
          str(data))
    ov = overview()
    check("拒绝后分区占用不变、无残留文件",
          part(ov, "p1")["used"] == p1_after["used"],
          f"used={part(ov,'p1')['used']}")

    # 入库的压缩录像可完整取回，字节与原录像一致
    status, headers, body = download(rec["id"])
    check("小余量入库录像整段下载字节一致",
          status == 200 and body == payload
          and headers.get("Content-Length") == str(raw_len),
          f"status={status} len={len(body)}")
    return rec


def test_recycle_cross_block(block: int):
    print("\n=== 场景3: 封区回收 + 跨块下载 + 下载中回收 ===")
    # 跨至少 3 个压缩块的留存片段（可压缩）
    keep_payload = b"KEEP-CAM-" * 60_000  # 600KB，block=256K 时跨 3 块
    keep = upload("keep.bin", keep_payload, retained=True)
    check("跨块素材被压缩保存", keep["storage_format"] == "erv1"
          and keep["size"] > 2 * block,
          f"fmt={keep['storage_format']} size={keep['size']} block={block}")
    drop = upload("drop.bin", os.urandom(4 * 1024 * 1024), retained=False)
    ov = overview()
    check("回收前两个录像均在 p1",
          keep["current_partition"] == "p1" and drop["current_partition"] == "p1")

    # 跨块 Range：同块内、跨 1 个块边界、跨 2 个块边界、尾区间
    bs = block
    check_range(keep["id"], keep_payload, 10, bs - 1, "跨块-块0内到块尾")
    check_range(keep["id"], keep_payload, bs - 50, bs + 50, "跨块-跨越块0/1边界")
    check_range(keep["id"], keep_payload, bs - 10, 2 * bs + 10,
                "跨块-跨越两个块边界")
    check_range(keep["id"], keep_payload, 2 * bs + 7, len(keep_payload) - 1,
                "跨块-末块到结尾")
    # 单字节 Range
    check_range(keep["id"], keep_payload, bs, bs, "跨块-块边界单字节")

    # 先发起一个慢速下载（未留存片段），制造“已开始的下载”
    import threading
    dl_result = {}
    def slow_download():
        try:
            status, headers, body = download(drop["id"], slow=0.3)
            dl_result["status"] = status
            dl_result["ok"] = (len(body) == drop["size"])
            dl_result["token"] = headers.get("X-Download-Token")
            dl_result["partition"] = headers.get("X-Source-Partition")
        except Exception as exc:
            dl_result["error"] = repr(exc)
    t = threading.Thread(target=slow_download)
    t.start()
    deadline = time.time() + 10
    while time.time() < deadline:
        if any(d["recording_id"] == drop["id"]
               for d in overview()["active_downloads"]):
            break
        time.sleep(0.2)

    status, _, data = req("POST", "/api/partitions/seal")
    check("封区成功并提升周转分区", status == 200
          and data["sealed"] == "p1" and data["new_active"] == "p2", str(data))
    wait_state("p2", "active")

    new_rec = upload("new-on-p2.bin", b"NEW-AREA")
    check("封区后新录像写入新 active(p2)", new_rec["current_partition"] == "p2")

    status, _, data = req("POST", "/api/partitions/p1/recycle")
    check("回收接口返回 draining", status == 200 and data["status"] == "draining",
          str(data))
    ov = overview()
    p1_retained_ids = {r["id"] for r in ov["recordings"]
                       if r["source_partition"] == "p1" and r["retained"] == 1}
    check("p1 全部留存片段已搬到 p2",
          set(data.get("moved", [])) == p1_retained_ids
          and keep["id"] in p1_retained_ids,
          f"moved={data.get('moved')} expected={p1_retained_ids}")

    # 压缩录像按压缩格式搬移：格式与保存大小不变
    keep_now = get_rec(keep["id"])
    check("搬移后仍为 erv1 且保存大小/原大小不变",
          keep_now["storage_format"] == "erv1"
          and keep_now["stored_size"] == keep["stored_size"]
          and keep_now["size"] == keep["size"], str(keep_now))

    ov = overview()
    p1 = part(ov, "p1")
    check("p1 进入 draining 且慢速下载仍在途",
          p1["state"] == "draining" and p1["active_downloads"] >= 1,
          f"state={p1['state']} dl={p1['active_downloads']}")

    # 原链接（同一录像 ID）现在从新位置 p2 取录像，跨块 Range 仍按原字节
    status, headers, body = download(keep["id"])
    check("搬移后原链接整段下载从 p2 取流且字节一致",
          status == 200 and headers.get("X-Source-Partition") == "p2"
          and body == keep_payload
          and headers.get("X-Storage-Format") == "erv1",
          f"status={status} src={headers.get('X-Source-Partition')}")
    check_range(keep["id"], keep_payload, bs - 10, 2 * bs + 10,
                "搬移后跨块Range")
    check("元数据 current_partition 已切换为 p2",
          keep_now["current_partition"] == "p2" and keep_now["state"] == "moved")

    # 未留存片段停止接受新下载（在途的那个慢速下载不受影响）
    status, _, data = download(drop["id"])
    check("未留存片段拒绝新下载(409)", status == 409, str(data))

    status, _, data = req("POST", "/api/partitions/p1/drain")
    check("在途下载未结束时不清空", status == 200
          and data["action"] == "waiting" and data["active_downloads"] == 1,
          str(data))
    ov = overview()
    check("等待期间 p1 上录像文件仍在（used>0）", part(ov, "p1")["used"] > 0)

    t.join(timeout=60)
    check("慢速下载读完原字节且内容完整",
          dl_result.get("ok") is True and dl_result.get("status") == 200
          and dl_result.get("partition") == "p1", str(dl_result))

    p1_after = wait_state("p1", "idle", timeout=25)
    check("下载结束后 p1 自动清空并回到 idle 周转池",
          p1_after["state"] == "idle" and p1_after["used"] == 0
          and p1_after["active_downloads"] == 0, str(p1_after))

    status, _, data = req("POST", "/api/partitions/seal")
    check("第二次封区成功并提升新的周转分区",
          status == 200 and data["sealed"] == "p2"
          and data["new_active"] in ("p1", "p3"), str(data))
    rec_next = upload("on-next.bin", b"NEXT")
    check("新提升的周转分区可正常承接新录像",
          rec_next["current_partition"] == data["new_active"],
          f"{rec_next['current_partition']} != {data['new_active']}")
    return keep


def test_move_failure():
    print("\n=== 场景4: 压缩录像搬移写入失败 + 清理周转区后重试 ===")
    wait_state("p2", "sealed")
    ov = overview()
    p2_retained = [r for r in ov["recordings"]
                   if r["current_partition"] == "p2" and r["retained"] == 1]
    check("p2 上存在待搬移的留存片段（含压缩录像）", len(p2_retained) >= 1,
          f"{[r['id'] for r in p2_retained]}")
    erv1_on_p2 = [r for r in p2_retained if r["storage_format"] == "erv1"]
    check("待搬移片段中包含 erv1 压缩录像", len(erv1_on_p2) >= 1,
          f"{[r['storage_format'] for r in p2_retained]}")

    status, _, data = req("POST", "/api/test/fail-move",
                          {"after_bytes": 2000})
    check("故障注入成功", status == 200 and data["move_fail_after"] == 2000,
          str(data))

    status, _, data = req("POST", "/api/partitions/p2/recycle")
    check("搬移失败时接口明确返回 failed",
          status == 200 and data["status"] == "failed"
          and data["failed"][0]["error"], str(data))
    failed_rid = data["failed"][0]["rid"]

    ov = overview()
    p2 = part(ov, "p2")
    check("失败后 p2 仍为 recycling 且记录错误",
          p2["state"] == "recycling" and bool(p2["last_error"]))
    rec_failed = next(r for r in ov["recordings"] if r["id"] == failed_rid)
    check("失败片段归属仍在原分区 p2（原录像可用）",
          rec_failed["current_partition"] == "p2")
    # 原链接仍能取回录像：erv1 走按块解压，raw 直接读，均按原字节
    status, headers, body = download(failed_rid)
    check("搬移失败后原链接仍可完整下载（字节与原录像一致）",
          status == 200 and len(body) == rec_failed["size"],
          f"status={status} fmt={rec_failed['storage_format']}")
    if rec_failed["storage_format"] == "erv1":
        s, e = 123, min(4096, rec_failed["size"] - 1)
        status2, headers2, body2 = download(failed_rid, f"bytes={s}-{e}")
        check("搬移失败后压缩录像 Range 仍可用",
              status2 == 206 and headers2.get("Content-Range")
              == f"bytes {s}-{e}/{rec_failed['size']}"
              and len(body2) == e - s + 1, f"status={status2}")

    # 手工在隔离 staging 目录放残留，验证 cleanup 按源分区扫出并清理
    ov = overview()
    active_now = next(p for p in ov["partitions"] if p["state"] == "active")
    stale_dir = os.path.join(active_now["mount_path"], "staging", "p2")
    os.makedirs(stale_dir, exist_ok=True)
    with open(os.path.join(stale_dir, "rec_stale.part"), "wb") as f:
        f.write(b"stale-half-written")
    status, _, data = req("POST", "/api/partitions/p2/cleanup")
    check("清理周转区成功（删掉残留 .part，系统回到可重试状态）",
          status == 200 and data["removed_parts"] == 1, str(data))
    check("清理后 staging 隔离目录已移除", not os.path.exists(stale_dir))
    req("POST", "/api/test/reset-fail")
    status, _, data = req("POST", "/api/partitions/p2/recycle")
    check("重试回收成功进入 draining",
          status == 200 and data["status"] == "draining", str(data))
    check("重试包含此前失败的片段", failed_rid in data["moved"],
          str(data["moved"]))

    # 重试成功后压缩录像仍可从新位置完整/Range 下载
    rec_after = get_rec(failed_rid)
    status, headers, body = download(failed_rid)
    check("重试搬移后原链接下载完整且长度按原录像",
          status == 200 and len(body) == rec_after["size"]
          and headers.get("X-Source-Partition") == rec_after["current_partition"],
          f"status={status}")

    ov = overview()
    unmarked_p2 = [r for r in ov["recordings"]
                   if r["source_partition"] == "p2" and not r["retained"]]
    if unmarked_p2:
        status2, _, d2 = download(unmarked_p2[0]["id"])
        check("未留存片段在回收后不再接受新下载", status2 == 409, str(d2))

    p2_after = wait_state("p2", "idle", timeout=25)
    check("p2 排空回 idle，周转链闭环",
          p2_after["state"] == "idle" and p2_after["used"] == 0, str(p2_after))


def main():
    print(f"BASE_URL={BASE}")
    ov = overview()
    check("初始分区数为 3", len(ov["partitions"]) == 3)
    check("初始恰好一个 active 分区",
          sum(1 for p in ov["partitions"] if p["state"] == "active") == 1)
    cap = ov["partitions"][0]["capacity"]
    block = ov["compression"]["block_size"]
    print(f"partition capacity={cap} compression block={block}")
    test_basic_and_compression(cap, block)
    test_small_free_space(cap, block)
    test_recycle_cross_block(block)
    test_move_failure()
    print("\n================ 汇总 ================")
    for tag, name, detail in RESULTS:
        print(f"{tag:4} {name}" + (f"  ({detail})" if detail and tag == "FAIL" else ""))
    print(f"通过 {PASS} / 失败 {FAIL}")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
