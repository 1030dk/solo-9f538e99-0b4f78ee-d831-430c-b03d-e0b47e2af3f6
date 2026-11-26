"""紧凑批量 what-if 复盘测试。

覆盖任务硬要求：
- ≤10 万包、包号唯一、初始交换机 / 到达拍二选一的硬校验；
- 同拍来包按输入顺序 FIFO、限速/缓冲按实际包数；
- 跨切路分批放行时按实际放行拍选路；
- 每拍表项/缓冲/正常+偏路径送达/异常计数；
- report_id + packet_id 查放行拍、逐跳轨迹、异常、终态；
- 只保留最近一份成功报告（失败不清空旧报告）；
- 规模化不变量：位置与放行批次不变时，加包不推高
  forward_decisions / retained_records；
- 单包重演结论与普通 run_whatif 完全一致（随机 parity）。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.compact import compact_store, run_compact_whatif, replay_single_packet
from app.main import app
from app.whatif import run_whatif

client = TestClient(app)


@pytest.fixture(autouse=True)
def _isolate_compact_singleton():
    """每个用例前后保存/恢复全局单例与自增报告号，避免污染同会话的其他测试模块。"""
    saved_current = compact_store._current
    saved_seq = compact_store._seq
    compact_store._current = None
    compact_store._seq = 0
    yield
    compact_store._current = saved_current
    compact_store._seq = saved_seq

TOPO = {
    "old_path": ["I", "S", "A", "E"],
    "new_path": ["I", "S", "B", "E"],
    "table_capacities": {"I": 2, "S": 2, "A": 1, "B": 1, "E": 1},
    "buffer_capacity": 100,
}


def _cross_cutover_body(n: int = 6, rate: int | None = 2) -> dict:
    return {
        **TOPO,
        "packets": [{"id": f"P{i}", "arrival_tick": 1} for i in range(1, n + 1)],
        "script": [
            {"tick": 1, "action": "add", "switch": "S"},
            {"tick": 2, "action": "add", "switch": "B"},
        ],
        "release_per_tick": rate,
        "cutover_tick": 3,
        "replay_ticks": 8,
    }


def test_compact_endpoint_visible_in_docs():
    spec = client.get("/openapi.json").json()
    assert "/api/v1/whatif/compact" in spec["paths"]
    assert "/api/v1/whatif/compact/{report_id}/packets/{packet_id}" in spec["paths"]


def test_cross_cutover_batches_select_route_by_actual_release_tick():
    r = client.post("/api/v1/whatif/compact", json=_cross_cutover_body())
    assert r.status_code == 200, r.text
    d = r.json()
    rid = d["report_id"]

    # 6 包同拍到达，每拍放 2：t1/t2 旧平面各 2，t3 新平面 2。
    assert [(b["tick"], b["plane"], b["count"]) for b in d["release_batches"]] == [
        (1, "old", 2), (2, "old", 2), (3, "new", 2),
    ]
    expected = {
        "P1": (1, "old", ["S", "A", "E"]),
        "P2": (1, "old", ["S", "A", "E"]),
        "P3": (2, "old", ["S", "A", "E"]),
        "P4": (2, "old", ["S", "A", "E"]),
        "P5": (3, "new", ["S", "B", "E"]),
        "P6": (3, "new", ["S", "B", "E"]),
    }
    for pid, (tick, plane, visited) in expected.items():
        q = client.get(f"/api/v1/whatif/compact/{rid}/packets/{pid}").json()
        assert q["release_tick"] == tick, pid
        assert q["release_plane"] == plane, pid
        assert q["visited_switches"] == visited, pid
        assert q["final_state"] == "delivered", pid
        assert q["anomalies"] == [], pid

    # 每拍计数合计 = 6 个正常送达，0 偏路径，0 异常。
    assert sum(t["delivered_normal"] for t in d["ticks"]) == 6
    assert sum(t["delivered_offpath"] for t in d["ticks"]) == 0
    assert sum(t["anomaly_event_count"] for t in d["ticks"]) == 0
    # 每拍都带表项视图与实际缓冲量。
    for t in d["ticks"]:
        assert t["tables"] and all("used" in x and "capacity" in x for x in t["tables"])
        assert "used" in t["buffer"]


def test_same_tick_input_order_drives_fifo_batches():
    body = _cross_cutover_body(n=5, rate=1)
    body["cutover_tick"] = 3
    body["replay_ticks"] = 9
    d = client.post("/api/v1/whatif/compact", json=body).json()
    rid = d["report_id"]
    got = []
    for i in range(1, 6):
        q = client.get(f"/api/v1/whatif/compact/{rid}/packets/P{i}").json()
        got.append((q["release_tick"], q["release_plane"]))
    # 输入顺序 P1..P5 即 FIFO：t1 old, t2 old, t3/t4/t5 new
    assert got == [(1, "old"), (2, "old"), (3, "new"), (4, "new"), (5, "new")]


def test_scale_invariance_of_decisions_and_retained_records_existing():
    def mass(n: int):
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

    d_small = client.post("/api/v1/whatif/compact", json=mass(50)).json()
    d_big = client.post("/api/v1/whatif/compact", json=mass(5000)).json()

    assert d_big["forward_decisions"] == d_small["forward_decisions"] > 0
    assert d_big["retained_records"] == d_small["retained_records"] > 0
    assert d_big["metrics"]["table_state_records"] == 4
    assert d_big["metrics"]["trajectory_records"] == 1
    # 计数按实际包数加权
    assert d_small["totals"]["delivered_offpath"] == 50
    assert d_big["totals"]["delivered_offpath"] == 5000
    assert d_big["ticks"][0]["anomaly_event_count"] == 5000

    q = client.get(
        f"/api/v1/whatif/compact/{d_big['report_id']}/packets/M001234"
    ).json()
    assert q["final_state"] == "delivered_offpath"
    assert q["visited_switches"] == ["S", "B", "E"]
    assert [a["code"] for a in q["anomalies"]] == [
        "in_flight_hit_changed_table", "offpath_lookup", "offpath_lookup",
    ]


def test_scale_invariance_arrivals_single_batch():
    def arrivals(n: int):
        return {
            **TOPO,
            "packets": [{"id": f"A{i}", "arrival_tick": 1} for i in range(n)],
            "release_per_tick": None,
            "replay_ticks": 6,
        }

    d1 = client.post("/api/v1/whatif/compact", json=arrivals(100)).json()
    d2 = client.post("/api/v1/whatif/compact", json=arrivals(9000)).json()
    assert d2["forward_decisions"] == d1["forward_decisions"]
    assert d2["retained_records"] == d1["retained_records"]
    assert d2["totals"]["delivered_normal"] == 9000


def test_only_latest_successful_report_is_kept():
    r1 = client.post("/api/v1/whatif/compact", json=_cross_cutover_body(2))
    id1 = r1.json()["report_id"]
    r2 = client.post("/api/v1/whatif/compact", json=_cross_cutover_body(4))
    id2 = r2.json()["report_id"]
    assert id1 != id2

    assert client.get(f"/api/v1/whatif/compact/{id1}").status_code == 404
    assert client.get(f"/api/v1/whatif/compact/{id2}").status_code == 200
    assert client.get("/api/v1/whatif/compact/latest").status_code == 200
    assert client.get("/api/v1/whatif/compact/latest/packets/P1").status_code == 200

    # 失败请求不能顶掉最近一份成功报告
    bad = _cross_cutover_body(100001)
    assert client.post("/api/v1/whatif/compact", json=bad).status_code == 422
    assert client.get(f"/api/v1/whatif/compact/{id2}").status_code == 200

    # 未知包号 404
    assert client.get(f"/api/v1/whatif/compact/{id2}/packets/NOPE").status_code == 404
    # 未知报告号 404
    assert client.get("/api/v1/whatif/compact/compact-999999/packets/P1").status_code == 404


def test_hard_validation_chinese_422():
    base = {"old_path": ["I", "E"], "new_path": ["I", "X", "E"],
            "table_capacities": 1, "buffer_capacity": 2}
    # 包号唯一
    r = client.post("/api/v1/whatif/compact", json={
        **base, "packets": [{"id": "Z", "switch": "I"}, {"id": "Z", "switch": "I"}]})
    assert r.status_code == 422
    assert any("唯一" in e["msg"] for e in r.json()["detail"])

    # 超过 10 万
    r = client.post("/api/v1/whatif/compact", json={
        **base, "packets": [{"id": f"Z{i}", "switch": "I"} for i in range(100001)]})
    assert r.status_code == 422
    assert any("100000" in e["msg"] or "10 万" in e["msg"] for e in r.json()["detail"])

    # 既无交换机也无到达拍
    r = client.post("/api/v1/whatif/compact", json={**base, "packets": [{"id": "Q"}]})
    assert r.status_code == 422

    # 初始交换机不在旧路
    r = client.post("/api/v1/whatif/compact",
                    json={**base, "packets": [{"id": "Q", "switch": "NO"}]})
    assert r.status_code == 422

    # 到达拍超 12
    r = client.post("/api/v1/whatif/compact",
                    json={**base, "packets": [{"id": "Q", "arrival_tick": 13}]})
    assert r.status_code == 422


def test_100k_packets_succeed_and_query():
    body = {
        "old_path": ["I", "E"], "new_path": ["I", "X", "E"],
        "table_capacities": 1, "buffer_capacity": 100000,
        "packets": [{"id": f"K{i}", "switch": "I"} for i in range(100000)],
        "replay_ticks": 2,
    }
    r = client.post("/api/v1/whatif/compact", json=body)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["packet_count"] == 100000
    q = client.get(f"/api/v1/whatif/compact/{d['report_id']}/packets/K99999")
    assert q.status_code == 200
    assert q.json()["final_state"] == "delivered"


@pytest.mark.parametrize("endpoint", [
    "/api/v1/reports/{rid}/packets/P1",
    "/api/v1/whatif/reports/{rid}/packets/P1",
    "/api/v1/compact/{rid}/packets/P1",
])
def test_path_aliases(endpoint):
    d = client.post("/api/v1/whatif/compact", json=_cross_cutover_body(1)).json()
    rid = d["report_id"]
    assert client.get(endpoint.format(rid=rid)).status_code == 200


def test_query_param_and_post_query_aliases():
    d = client.post("/api/v1/whatif/compact", json=_cross_cutover_body(1)).json()
    rid = d["report_id"]
    r = client.get("/api/v1/whatif/compact/packet",
                   params={"report_id": rid, "packet_id": "P1"})
    assert r.status_code == 200 and r.json()["packet_id"] == "P1"
    r = client.post("/api/v1/whatif/compact/query",
                    json={"report_id": rid, "packet_id": "P1"})
    assert r.status_code == 200


def test_parity_with_original_whatif_on_mixed_scenario():
    """紧凑单包重演的终态/轨迹/异常/放行拍必须与原 run_whatif 一致。"""
    body = {
        "old_path": ["I", "U", "V", "S", "E"],
        "new_path": ["I", "S", "N", "E"],
        "table_capacities": {"I": 2, "U": 1, "V": 1, "S": 1, "N": 1, "E": 1},
        "buffer_capacity": 5,
        "packets": [
            {"id": "E01", "switch": "V"},
            {"id": "E02", "switch": "S"},
            {"id": "Z1", "arrival_tick": 2},
            {"id": "Z2", "arrival_tick": 6},
        ],
        "script": [{"tick": 3, "action": "delete", "switch": "V"}],
        "cutover_tick": 5,
        "replay_ticks": 10,
    }
    stored = run_compact_whatif(body)

    drill = {
        "old_path": body["old_path"], "new_path": body["new_path"],
        "table_capacities": body["table_capacities"], "buffer_capacity": 5,
        "existing_packets": [
            {"id": "E01", "switch": "V"}, {"id": "E02", "switch": "S"}],
        "arrival_ticks": [2, 6], "deadline": 10,
    }
    old = run_whatif(drill, body["script"], cutover_tick=5, ticks=10)
    omap = {p["packet_id"]: p for p in old["packet_trajectories"]}

    for pid, old_pid in [("E01", "E01"), ("E02", "E02"), ("Z1", "A2"), ("Z2", "A6")]:
        q = replay_single_packet(stored, pid)
        o = omap[old_pid]
        assert q["final_state"] == o["final_state"], pid
        assert q["visited_switches"] == o["visited_switches"], pid
        assert q["released_tick"] == o["released_tick"], pid
        codes_q = [v["code"] for v in q["anomalies"]]
        codes_o = [v["code"] for v in old["violations"] if v.get("packet_id") == old_pid]
        assert codes_q == codes_o, pid
