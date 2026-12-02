#!/usr/bin/env python3
"""通过真实 HTTP 接口演练“接收窗模式”：交错停发 -> 点选到达 -> 试读 -> 读后续发。

场景（与 tests/test_recv_window.py 同一套数字）：
  初始 read_nxt=4000，共享接收窗 8 KiB -> 右沿 12192；
  连写 16 KiB（8 段 × 2 KiB），A/B 轮转只发出右沿内 4 段，
  两路 TCP 窗口各余 4 KiB，仍因接收窗满停发、8 KiB 压在 pending；
  乱序点选 4 段到达（含一次重复点击）-> 连续前缀收齐自动 DATA_ACK=12192，
  但右沿不动；
  试读 4 KiB -> 实际读出 [4000,8096)，右沿放开到 16288，立即续发 2 段；
  再试读 8 KiB -> 遇缺口只读出 [8096,12192)，右沿到 20384，剩余 2 段发完；
  点选新 4 段到达 -> 自动 DATA_ACK=20384；网管手工 TCP ACK 两路 -> 两级齐备回收。

用法：
  .venv/bin/python -I scripts/demo_recv_window.py            # 默认 http://127.0.0.1:8000
  .venv/bin/python -I scripts/demo_recv_window.py http://host:port

仅使用标准库。
"""
from __future__ import annotations

import json
import sys
import urllib.request
import urllib.error

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
MSS = 2048
KiB = 1024
INIT = 4000
EDGE0 = INIT + 8 * KiB        # 12192
EDGE1 = INIT + 4 * KiB + 8 * KiB  # 16288
EDGE2 = INIT + 16 * KiB       # 20384


def call(method: str, path: str, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = json.loads(e.read()).get("detail")
        raise SystemExit(f"[HTTP {e.code}] {method} {path}: {detail}") from e


def find_seg(st, dsn_start):
    for f in ("A", "B"):
        for s in st["subflows"][f]["segments"]:
            if s["dsn_range"][0] == dsn_start:
                return f, s["id"]
    raise SystemExit(f"未找到 DSN 起点 {dsn_start} 的已发段")


def show(title, st):
    rv = st["receiver"]
    a, b = st["subflows"]["A"], st["subflows"]["B"]
    print(f"\n=== {title} ===")
    print(f"  read_nxt={rv['read_nxt']} 接收窗右沿={rv['rwnd_right']} "
          f"自动DATA_ACK={st['connection']['data_ack']} "
          f"到达={rv['arrival_count']} 重复={rv['duplicate_count']}")
    print(f"  重组缓存={rv['arrived_ranges']} pending={st['pending_ranges']}")
    print(f"  A[{'在线' if a['online'] else '断开'}] sent={a['bytes_sent']:>6} "
          f"tcp_win_avail={a['window_available']:>5}")
    print(f"  B[{'在线' if b['online'] else '断开'}] sent={b['bytes_sent']:>6} "
          f"tcp_win_avail={b['window_available']:>5}")
    if rv.get("last_read"):
        lr = rv["last_read"]
        print(f"  最近试读: 请求 {lr['requested']} B -> 实际 {lr['ranges']} "
              f"({lr['bytes']} B, reason={lr['reason']})")


def arrive_dsn(st, dsn):
    flow, sid = find_seg(st, dsn)
    st = call("POST", "/api/recv/arrive", {"segment_id": sid})
    print(f"  点选 {flow} 路段 #{sid} DSN 起点 {dsn} 模拟到达")
    return st


def main():
    st = call("POST", "/api/reset", {"mode": "rwnd"})
    print(f"目标服务：{BASE}；模式={st['mode']}，两路在线="
          f"{st['subflows']['A']['online']}/{st['subflows']['B']['online']}")
    assert st["receiver"]["rwnd_right"] == EDGE0

    # 1) 连写 8 段共 16 KiB
    for _ in range(8):
        st = call("POST", "/api/write", {"size": MSS})
    show("1) 写入 16 KiB：右沿内只发出 4 段，两路 TCP 窗口各余 4 KiB -> 接收窗停发", st)
    assert len([s for f in 'AB' for s in st['subflows'][f]['segments']]) == 4
    assert st["receiver"]["rwnd_right"] == EDGE0
    assert st["subflows"]["A"]["window_available"] == 4 * KiB
    assert st["subflows"]["B"]["window_available"] == 4 * KiB
    assert st["pending_ranges"] == [[EDGE0, EDGE2]]

    # 2) 乱序点选到达（先点后半两段），中间重复点一次
    st = arrive_dsn(st, 8096)
    assert st["connection"]["data_ack"] == INIT, "有缺口时 DATA_ACK 不应推进"
    st = arrive_dsn(st, 10144)
    st = arrive_dsn(st, 10144)  # 同一段再点 -> 重复到达
    assert st["receiver"]["duplicate_count"] == 1
    st = arrive_dsn(st, 6048)
    st = arrive_dsn(st, 4000)
    show("2) 乱序点选 4 段 + 1 次重复：连续前缀收齐，自动 DATA_ACK=12192，右沿不动", st)
    assert st["connection"]["data_ack"] == EDGE0
    assert st["receiver"]["rwnd_right"] == EDGE0

    # 3) 试读 4 KiB
    st = call("POST", "/api/recv/read", {"size": 4 * KiB})
    show("3) 试读 4 KiB：实际读出 [4000,8096)，右沿->16288，立即续发 2 段", st)
    assert st["receiver"]["last_read"]["ranges"] == [[INIT, 8096]]
    assert st["receiver"]["rwnd_right"] == EDGE1
    assert len([s for f in 'AB' for s in st['subflows'][f]['segments']]) == 6
    assert st["pending_ranges"] == [[EDGE1, EDGE2]]

    # 4) 再试读 8 KiB：缺口在 12192（新段未到达）
    st = call("POST", "/api/recv/read", {"size": 8 * KiB})
    show("4) 再试读 8 KiB：遇缺口只读出 [8096,12192)，右沿->20384，剩余 2 段发完", st)
    assert st["receiver"]["last_read"]["ranges"] == [[8096, EDGE0]]
    assert st["receiver"]["last_read"]["reason"] == "gap"
    assert st["receiver"]["rwnd_right"] == EDGE2
    st = call("GET", "/api/state")
    assert len([s for f in 'AB' for s in st['subflows'][f]['segments']]) == 8
    assert st["pending_ranges"] == []
    assert st["subflows"]["A"]["window_available"] == 0
    assert st["subflows"]["B"]["window_available"] == 0

    # 5) 点选新发出的 4 段到达 -> 自动 DATA_ACK 补齐
    for dsn in (12192, 14240, 16288, 18336):
        st = arrive_dsn(st, dsn)
    show("5) 续发的 4 段全部到达：自动 DATA_ACK->20384", st)
    assert st["connection"]["data_ack"] == EDGE2

    # 6) TCP ACK 仍由网管提交：两路 ACK 到各自 send_nxt -> 两级齐备回收
    for name in ("A", "B"):
        cur = call("GET", "/api/state")
        st = call("POST", f"/api/subflow/{name}/tcp-ack",
                  {"ack_no": cur["subflows"][name]["send_nxt"]})
    show("6) 网管提交两路 TCP ACK 到 send_nxt：两级确认齐备，缓存回收", st)
    assert st["buffer"]["used"] == 0 and st["buffer"]["free"] == 32 * KiB
    assert st["connection"]["reclaim_base"] == EDGE2

    print("\n接收窗模式演练所有断言通过 ✔")
    print("结论：TCP 窗口余量不保证不停发；共享接收窗右沿（read_nxt+8KiB）")
    print("才是交错发送的硬约束；试读推进 read_nxt 后立即按两路 TCP 窗口续发。")


if __name__ == "__main__":
    main()
