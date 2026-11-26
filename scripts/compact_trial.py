"""紧凑复盘交付前试跑（真实 HTTP，默认 http://127.0.0.1:8000，可用 BASE_URL 覆盖）。

自测：
1. 同拍 6 包按输入顺序排队、每拍放 2、第 3 拍切新 -> 前 4 旧路 / 后 2 新路；
2. 5000 个同初始交换机包改道，计数按实际包数加权；
3. 放大到 50000 包后 forward_decisions / retained_records 不增长；
4. report_id+packet_id 查询、最近一份成功报告单例、失败不顶掉旧报告。

退出码 0 表示全部断言通过。
"""

from __future__ import annotations

import os
import sys

import httpx

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000")
COMPACT = "/api/v1/whatif/compact"


def cross_cutover_body() -> dict:
    return {
        "drill": {
            "old_path": ["I", "S", "A", "E"],
            "new_path": ["I", "S", "B", "E"],
            "table_capacities": {"I": 2, "S": 2, "A": 1, "B": 1, "E": 1},
            "buffer_capacity": 100,
        },
        "packets": [{"id": f"P{i}", "arrival_tick": 1} for i in range(1, 7)],
        "script": [
            {"tick": 1, "action": "add", "switch": "S"},
            {"tick": 2, "action": "add", "switch": "B"},
        ],
        "release_per_tick": 2,
        "cutover_tick": 3,
        "replay_ticks": 8,
    }


def mass_body(n: int) -> dict:
    return {
        "old_path": ["I", "S", "A", "E"],
        "new_path": ["I", "S", "B", "E"],
        "table_capacities": 1,
        "buffer_capacity": n,
        "packets": [{"id": f"M{i:06d}", "switch": "S"} for i in range(n)],
        "script": [
            {"tick": 1, "action": "replace", "switch": "S"},
            {"tick": 2, "action": "add", "switch": "B"},
        ],
        "replay_ticks": 4,
    }


def main() -> int:
    failures: list[str] = []
    with httpx.Client(base_url=BASE, timeout=30) as c:
        print("[health]", c.get("/health").json())

        # 1) 跨切路分批放行
        d = c.post(COMPACT, json=cross_cutover_body()).json()
        rid = d["report_id"]
        batches = [(b["tick"], b["plane"], b["count"]) for b in d["release_batches"]]
        print("[cutover] batches =", batches)
        if batches != [(1, "old", 2), (2, "old", 2), (3, "new", 2)]:
            failures.append(f"跨切路批次不符：{batches}")
        expect = {
            "P1": (1, "old", ["S", "A", "E"]),
            "P3": (2, "old", ["S", "A", "E"]),
            "P5": (3, "new", ["S", "B", "E"]),
            "P6": (3, "new", ["S", "B", "E"]),
        }
        for pid, (tick, plane, visited) in expect.items():
            q = c.get(f"{COMPACT}/{rid}/packets/{pid}").json()
            print(f"[cutover] {pid}: release=t{q['release_tick']}/{q['release_plane']} "
                  f"final={q['final_state']} visited={q['visited_switches']}")
            if (q["release_tick"], q["release_plane"], q["visited_switches"]) != (
                tick, plane, visited
            ):
                failures.append(f"{pid} 选路/轨迹错误：{q}")
            if q["final_state"] != "delivered":
                failures.append(f"{pid} 应正常送达，实际 {q['final_state']}")

        # 2)+3) 规模化不变量
        d5k = c.post(COMPACT, json=mass_body(5000)).json()
        m5k = d5k["metrics"]
        d50k = c.post(COMPACT, json=mass_body(50000)).json()
        m50k = d50k["metrics"]
        print("[scale] 5k :", {k: m5k[k] for k in
              ("forward_decisions", "retained_records", "table_state_records",
               "trajectory_records")})
        print("[scale] 50k:", {k: m50k[k] for k in
              ("forward_decisions", "retained_records", "table_state_records",
               "trajectory_records")})
        if m50k["forward_decisions"] != m5k["forward_decisions"]:
            failures.append("加包推高了 forward_decisions")
        if m50k["retained_records"] != m5k["retained_records"]:
            failures.append("加包推高了 retained_records")
        if d50k["totals"]["delivered_offpath"] != 50000:
            failures.append("偏路径送达计数未按实际包数加权")
        q = c.get(f"{COMPACT}/{d50k['report_id']}/packets/M012345").json()
        print("[scale] M012345:", q["release_tick"], q["final_state"],
              q["visited_switches"], [a["code"] for a in q["anomalies"]])
        if q["final_state"] != "delivered_offpath":
            failures.append("放大报告中的单包追查失败")

        # 4) 单例 + 失败保留旧报告
        old_rid = d5k["report_id"]
        new_rid = d50k["report_id"]
        if c.get(f"{COMPACT}/{old_rid}").status_code != 404:
            failures.append("旧报告应当只保留最近一份（404）")
        bad = mass_body(100001)
        r = c.post(COMPACT, json=bad)
        if r.status_code != 422:
            failures.append(f"超 10 万包应 422，实际 {r.status_code}")
        if c.get(f"{COMPACT}/{new_rid}").status_code != 200:
            failures.append("失败请求不应顶掉最近一份成功报告")
        if c.get(f"{COMPACT}/{new_rid}/packets/NOPE").status_code != 404:
            failures.append("未知包号应 404")

    if failures:
        print("\nTRIAL FAIL:")
        for f in failures:
            print(" -", f)
        return 1
    print("\nTRIAL PASS: 跨切路放行选路、批量计数、规模化指标、报告单例与单包追查均符合预期。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
