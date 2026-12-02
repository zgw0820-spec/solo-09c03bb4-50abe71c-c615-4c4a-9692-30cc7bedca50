"""接收窗模式端到端测试（FastAPI TestClient）。

核对题目要求的核心语义：
  * 每轮从空状态开始、两路在线；共享接收窗右沿 = 下一待读 DSN + 8 KiB；
  * 两路新发段都不越过同一右沿，且各路仍受自己 8 KiB TCP 窗口限制；
    两路 TCP 窗口都有余量时仍可能因接收窗满而停发；
  * 点选已发段可模拟乱序/重复到达；接收端按连续前缀自动回报 DATA_ACK；
  * TCP ACK 仍由网管提交；DATA_ACK / TCP ACK 都不移动右沿；
  * 填字节数试读从 read_nxt 取连续数据、遇缺口即停并回报实际区间；
  * 读出多少放开多少额度，有待发数据且任一路 TCP 窗口可用时立即续发；
  * 接收窗模式下手填 DATA_ACK 被拒绝；切回 legacy 后原行为不变。

运行：
    .venv/bin/python tests/test_recv_window.py
    .venv/bin/python -m pytest tests/ -q
"""
from __future__ import annotations

import sys
import unittest

sys.path.insert(0, ".")
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

MSS = 2048
KiB = 1024
TCP_WIN = 8 * KiB
RECV_WIN = 8 * KiB
INIT_DSN = 4000
EDGE0 = INIT_DSN + RECV_WIN          # 初始接收窗右沿 = 12192
WRITE_END = INIT_DSN + 16 * KiB      # 写 16 KiB 后的 write_nxt = 20384
READ1_END = INIT_DSN + 4 * KiB       # 第一次试读实际读出右端 = 8096
EDGE1 = READ1_END + RECV_WIN         # 读 4 KiB 后右沿 = 16288
READ2_END = EDGE0                    # 第二次试读实际读到 12192（缺口）
EDGE2 = READ2_END + RECV_WIN         # 右沿 = 20384


class RecvWindowTest(unittest.TestCase):
    def setUp(self):
        self.c = TestClient(app)
        r = self.c.post("/api/reset", json={"mode": "rwnd"})
        self.assertEqual(r.status_code, 200, r.text)

    # ------------------------------------------------------------------
    def s(self):
        return self.c.get("/api/state").json()

    def write_mss(self, n=8):
        for _ in range(n):
            r = self.c.post("/api/write", json={"size": MSS})
            self.assertEqual(r.status_code, 200, r.text)

    def arrive(self, segment_id):
        r = self.c.post("/api/recv/arrive",
                        json={"segment_id": segment_id})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def read(self, size):
        r = self.c.post("/api/recv/read", json={"size": size})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def tcp_ack(self, name, ack_no):
        r = self.c.post(f"/api/subflow/{name}/tcp-ack",
                        json={"ack_no": ack_no})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def all_segments(self, st=None):
        st = st or self.s()
        return [(f, s) for f in ("A", "B")
                for s in st["subflows"][f]["segments"]]

    def seg_id_at_dsn(self, dsn_start, st=None):
        for f, s in self.all_segments(st):
            if s["dsn_range"][0] == dsn_start:
                return s["id"]
        raise AssertionError(f"找不到 DSN 起点 {dsn_start} 的段")

    def arrive_edge_four(self):
        """点选初始右沿内的 4 个段（乱序），并对其中一段再点一次模拟重复。"""
        # 乱序：先点最后一段 [10144,12192) 与倒数第二段 [8096,10144)
        self.arrive(self.seg_id_at_dsn(10144))
        st = self.s()
        self.assertEqual(st["connection"]["data_ack"], INIT_DSN)  # 前缀有缺口
        self.arrive(self.seg_id_at_dsn(8096, st))
        # 重复到达：再次点 [10144,12192)
        dup_id = self.seg_id_at_dsn(10144, self.s())
        self.arrive(dup_id)
        st = self.s()
        self.assertEqual(st["receiver"]["duplicate_count"], 1)
        self.assertEqual(st["connection"]["data_ack"], INIT_DSN)
        # 补齐 [6048,8096)、[4000,6048) 后连续前缀收齐
        self.arrive(self.seg_id_at_dsn(6048))
        self.arrive(self.seg_id_at_dsn(4000))
        return self.s()

    # ------------------------------------------------------------------
    def test_01_fresh_round_empty_both_online_edge(self):
        r = self.s()
        self.assertEqual(r["mode"], "rwnd")
        self.assertEqual(r["config"]["recv_win"], RECV_WIN)
        self.assertTrue(r["subflows"]["A"]["online"])
        self.assertTrue(r["subflows"]["B"]["online"])
        rv = r["receiver"]
        self.assertEqual(rv["read_nxt"], INIT_DSN)
        self.assertEqual(rv["rwnd"], RECV_WIN)
        self.assertEqual(rv["rwnd_right"], EDGE0)
        self.assertEqual(rv["arrived_ranges"], [])
        self.assertEqual(rv["received_ranges"], [])
        self.assertIsNone(rv["last_read"])
        self.assertEqual(r["connection"]["data_ack"], INIT_DSN)
        self.assertEqual(r["buffer"]["used"], 0)

    def test_02_stall_with_tcp_windows_still_having_room(self):
        self.write_mss(8)  # 16 KiB
        st = self.s()
        rv = st["receiver"]
        # 从未试读：右沿停在初始值，任何确认都没动它
        self.assertEqual(rv["rwnd_right"], EDGE0)
        self.assertEqual(rv["read_nxt"], INIT_DSN)
        # 共享右沿只允许 DSN < 12192：恰好 4 段
        segs = self.all_segments(st)
        self.assertEqual(len(segs), 4)
        self.assertEqual(max(s["dsn_range"][1] for _, s in segs), EDGE0)
        for _, s in segs:
            self.assertLessEqual(s["dsn_range"][1], EDGE0)
        # 轮转 A/B/A/B：两路各发 2 段共 4 KiB，各自 8 KiB TCP 窗口还剩 4 KiB
        A, B = st["subflows"]["A"], st["subflows"]["B"]
        self.assertEqual(A["bytes_sent"], 2 * MSS)
        self.assertEqual(B["bytes_sent"], 2 * MSS)
        self.assertEqual(A["window_in_use"], 2 * MSS)
        self.assertEqual(B["window_in_use"], 2 * MSS)
        self.assertEqual(A["window_available"], TCP_WIN - 2 * MSS)
        self.assertEqual(B["window_available"], TCP_WIN - 2 * MSS)
        # 两路 TCP 都有余量，但共享接收窗已满：8 KiB 仍压在 pending
        self.assertEqual(
            sum(e - s for s, e in st["pending_ranges"]), 8 * 1024)
        self.assertEqual(st["pending_ranges"], [[EDGE0, WRITE_END]])
        # A 的两段 DSN（轮转奇数位）
        self.assertEqual(A["unacked_dsn_ranges"],
                         [[4000, 6048], [8096, 10144]])
        self.assertEqual(B["unacked_dsn_ranges"],
                         [[6048, 8096], [10144, 12192]])

    def test_03_out_of_order_arrival_auto_ack_and_duplicate(self):
        self.write_mss(8)
        st = self.arrive_edge_four()
        rv = st["receiver"]
        # 连续前缀 [4000,12192) 收齐 -> 自动 DATA_ACK 到右沿
        self.assertEqual(st["connection"]["data_ack"], EDGE0)
        self.assertEqual(rv["received_ranges"], [[INIT_DSN, EDGE0]])
        self.assertEqual(rv["arrived_ranges"], [[INIT_DSN, EDGE0]])
        self.assertEqual(rv["arrival_count"], 5)   # 4 段 + 1 次重复点击
        self.assertEqual(rv["duplicate_count"], 1)
        # 关键：自动 DATA_ACK 不移动接收窗右沿
        self.assertEqual(rv["rwnd_right"], EDGE0)
        self.assertEqual(rv["read_nxt"], INIT_DSN)

    def test_04_read_releases_quota_and_resumes_immediately(self):
        self.write_mss(8)
        self.arrive_edge_four()

        # ---- 第一次试读 4 KiB（=2 段）：实际读出 [4000,8096) ----
        st = self.read(4 * KiB)
        lr = st["receiver"]["last_read"]
        self.assertEqual(lr["requested"], 4 * KiB)
        self.assertEqual(lr["bytes"], 4 * KiB)
        self.assertEqual(lr["ranges"], [[INIT_DSN, READ1_END]])
        self.assertEqual(lr["reason"], "size")
        self.assertEqual(st["receiver"]["read_nxt"], READ1_END)
        self.assertEqual(st["receiver"]["rwnd_right"], EDGE1)  # 16288
        # 重组缓存扣除已读部分，剩下 [8096,12192)
        self.assertEqual(st["receiver"]["arrived_ranges"],
                         [[READ1_END, EDGE0]])
        # 读出 4 KiB 放开 4 KiB 额度：pump 立即续发 2 段到新右沿 16288
        segs = self.all_segments(st)
        self.assertEqual(len(segs), 6)
        self.assertEqual(max(s["dsn_range"][1] for _, s in segs), EDGE1)
        self.assertEqual(st["pending_ranges"], [[EDGE1, WRITE_END]])
        A, B = st["subflows"]["A"], st["subflows"]["B"]
        self.assertEqual(A["bytes_sent"], 3 * MSS)   # 各 3 段 = 6 KiB
        self.assertEqual(B["bytes_sent"], 3 * MSS)
        self.assertEqual(A["window_available"], TCP_WIN - 3 * MSS)  # 余 2 KiB
        self.assertEqual(B["window_available"], TCP_WIN - 3 * MSS)

        # ---- 第二次试读 8 KiB：[8096,12192) 之后新段未到达 -> 缺口即停 ----
        st = self.read(8 * KiB)
        lr = st["receiver"]["last_read"]
        self.assertEqual(lr["bytes"], EDGE0 - READ1_END)   # 4096
        self.assertEqual(lr["ranges"], [[READ1_END, READ2_END]])  # [8096,12192)
        self.assertEqual(lr["reason"], "gap")
        self.assertEqual(st["receiver"]["read_nxt"], READ2_END)    # 12192
        self.assertEqual(st["receiver"]["rwnd_right"], EDGE2)     # 20384
        self.assertEqual(st["receiver"]["arrived_ranges"], [])
        # 再放开 4 KiB：剩余 2 段立即发出，16 KiB 全部上车
        st = self.s()
        segs = self.all_segments(st)
        self.assertEqual(len(segs), 8)
        self.assertEqual(st["pending_ranges"], [])
        self.assertEqual(max(s["dsn_range"][1] for _, s in segs), WRITE_END)
        # 此时两路 TCP 窗口也刚好全部占满（各 8 KiB）
        self.assertEqual(st["subflows"]["A"]["window_available"], 0)
        self.assertEqual(st["subflows"]["B"]["window_available"], 0)

    def test_05_read_at_hole_reads_zero_and_keeps_stall(self):
        self.write_mss(8)
        # 不点击任何到达：read_nxt=4000 处就是缺口
        st = self.read(2 * MSS)
        lr = st["receiver"]["last_read"]
        self.assertEqual(lr["bytes"], 0)
        self.assertEqual(lr["ranges"], [])
        self.assertEqual(lr["reason"], "gap")
        self.assertEqual(st["receiver"]["read_nxt"], INIT_DSN)
        self.assertEqual(st["receiver"]["rwnd_right"], EDGE0)
        self.assertEqual(len(self.all_segments(st)), 4)  # 没有额度可放

    def test_06_manual_data_ack_rejected_in_rwnd_but_legacy_restores(self):
        self.write_mss(1)
        r = self.c.post("/api/data-ack",
                        json={"ack_dsn": INIT_DSN + MSS})
        self.assertEqual(r.status_code, 400)
        self.assertIn("自动", r.json()["detail"])
        # 切回 legacy（reset 不带 mode 也应默认 legacy，兼容旧调用）
        r = self.c.post("/api/reset")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["mode"], "legacy")
        r = self.c.post("/api/write", json={"size": MSS})
        self.assertEqual(r.status_code, 200, r.text)
        r = self.c.post("/api/data-ack",
                        json={"ack_dsn": INIT_DSN + MSS})
        self.assertEqual(r.status_code, 200, r.text)

    def test_07_auto_ack_plus_manual_tcp_ack_reclaims(self):
        """完整驱动：到达/试读循环把 16 KiB 全部发出并读出，
        自动 DATA_ACK 到 write_nxt；网管手工 TCP ACK 两路后两级齐备回收。"""
        self.write_mss(8)
        for _ in range(12):
            st = self.s()
            for _, s in self.all_segments(st):
                self.arrive(s["id"])
            self.read(32 * 1024)  # 一次尽量读，遇缺口停
            st = self.s()
            if (st["receiver"]["read_nxt"] == WRITE_END
                    and not st["pending_ranges"]):
                break
        st = self.s()
        self.assertEqual(st["receiver"]["read_nxt"], WRITE_END)
        self.assertEqual(st["connection"]["data_ack"], WRITE_END)
        self.assertEqual(st["pending_ranges"], [])
        # DATA_ACK 虽到齐，但两路都未 TCP ACK -> 缓存一个字节都不回收
        self.assertEqual(st["connection"]["reclaim_base"], INIT_DSN)
        self.assertEqual(st["buffer"]["used"], 16 * 1024)
        # 网管逐路提交 TCP ACK 到各自 send_nxt（序号空间独立）
        for name in ("A", "B"):
            cur = self.s()
            self.tcp_ack(name, cur["subflows"][name]["send_nxt"])
        st = self.s()
        self.assertEqual(st["subflows"]["A"]["unacked_dsn_ranges"], [])
        self.assertEqual(st["subflows"]["B"]["unacked_dsn_ranges"], [])
        self.assertEqual(st["connection"]["reclaim_base"], WRITE_END)
        self.assertEqual(st["buffer"]["used"], 0)
        self.assertEqual(st["buffer"]["free"], 32 * 1024)

    def test_08_bad_mode_and_bad_read_validation(self):
        r = self.c.post("/api/reset", json={"mode": "turbo"})
        self.assertEqual(r.status_code, 400)
        r = self.c.post("/api/recv/read", json={"size": 0})
        self.assertEqual(r.status_code, 422)  # pydantic 校验
        r = self.c.post("/api/recv/arrive", json={"segment_id": 99999})
        self.assertEqual(r.status_code, 404)  # 段不存在

    def test_09_page_contains_recv_window_controls(self):
        r = self.c.get("/")
        self.assertEqual(r.status_code, 200)
        text = r.text
        for marker in ("接收窗模式", "接收窗右沿", "/api/recv/read",
                       "/api/recv/arrive", "switchMode", "renderRecv",
                       "doRecvRead", "arriveSeg"):
            self.assertIn(marker, text, f"页面缺少 {marker}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
