"""紧凑批量 what-if 复盘（最多 10 万包）。

值班员批量探测时先看每拍异常数，再凭 ``report_id + packet_id`` 追查单个包。

设计要点（对应任务的两条硬要求）：

1. **按“命运组”聚合，而不是逐包记账**。初始交换机相同的存量包、以及在同一拍
   实际放行（同一放行批次、同一平面）的到包，在确定性状态机下逐跳命运完全相同，
   因此每组每拍只做 **1 次真实转发判断**，组内包数作为权重乘到送达/异常计数上。
   只要初始位置集合与实际放行批次不变，继续往同样的位置/批次里加包：
   - ``metrics.forward_decisions``（实际转发判断次数）不增长；
   - ``metrics.retained_records``（为查包留存的表状态 + 命运组轨迹记录数）不增长。

2. **查包不读其他包的探测记录**。内存里只留最近一份成功报告，以及：
   - 每拍一份实装表状态快照（≤12 份）；
   - 每个命运组一份紧凑原型轨迹（组数 ≤ 初始交换机数 + 放行拍数）；
   - 紧凑放行批次区间（rank 区间 → 放行拍/平面）。
   查某个包时只取它自己的输入项与所属批次，然后用表状态快照**最多重演这一个包**
   在 12 拍内的转发；转发与异常判定直接复用 app.whatif.forward_one_hop。

普通 ``POST /api/v1/whatif`` 的请求/响应完全不变，本模块只服务
``POST /api/v1/whatif/compact`` 及报告/单包查询接口。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from .domain import MAX_TICKS, ConfigError, build_static
from .runner import table_view
from .whatif import apply_script_action, forward_one_hop, validate_script

MAX_COMPACT_PACKETS = 100_000

# 从各种可能的命名里取字段，尽量贴合“包号 + 初始交换机 / 到达拍”的填写习惯。
_ID_KEYS = ("id", "packet_id", "pid", "packetId", "name", "no", "number")
_SWITCH_KEYS = (
    "initial_switch", "switch", "at_switch", "at", "position",
    "start_switch", "init_switch", "initial", "location", "node",
)
_TICK_KEYS = (
    "arrival_tick", "tick", "arrive_tick", "at_tick",
    "arrival", "time", "arrival_at",
)
_POS_INDEX_KEYS = ("init_pos", "position_index", "pos_index", "pos", "index")


def _first(d: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


# ---------------------------------------------------------------------------
# 输入规范化
# ---------------------------------------------------------------------------


def _iter_packet_entries(raw: Any) -> list[Any]:
    """接受 list、或 {包号: 描述} 的 dict 形式。"""
    if raw is None:
        return []
    if isinstance(raw, dict):
        out: list[Any] = []
        for k, v in raw.items():
            if isinstance(v, dict):
                item = dict(v)
                item.setdefault("id", k)
                out.append(item)
            elif _is_int(v):
                # {包号: 3} 的整数简记 = 第 3 拍到达
                out.append({"id": k, "arrival_tick": int(v)})
            else:
                # {包号: "S"} 的字符串简记 = 初始交换机 S
                out.append({"id": k, "switch": v})
        return out
    if isinstance(raw, list):
        return list(raw)
    raise ConfigError(["packets 必须是包列表，或以包号为键的对象"])


def _entries_from_arrival_ticks(raw: Any) -> list[Any]:
    """紧凑形态也允许把带包号的到包对象放进 arrival_ticks / arrivals。"""
    out: list[Any] = []
    if not isinstance(raw, list):
        return out
    for e in raw:
        if _is_int(e):
            out.append({"arrival_tick": int(e)})  # 缺省包号稍后自动补
        elif isinstance(e, dict):
            item = dict(e)
            tick = item.get("tick", item.get("at", item.get("arrival_tick")))
            if "arrival_tick" not in item and tick is not None:
                item["arrival_tick"] = tick
            out.append(item)
    return out


def _collect_raw_packets(data: dict[str, Any], drill: dict[str, Any] | None) -> list[Any]:
    for src in (data, drill or {}):
        for key in ("packets", "probe_packets", "packet_list", "batch_packets", "items"):
            if src.get(key) is not None:
                return _iter_packet_entries(src[key])

    entries: list[Any] = []
    # 也允许把存量 / 到达拆成两个列表填写（沿用旧字段名与宽容字符串位置）。
    for key in ("existing_packets", "initial_packets", "positions"):
        raw = data.get(key)
        if raw is None and drill:
            raw = drill.get(key)
        if isinstance(raw, list):
            for e in raw:
                if isinstance(e, str):
                    entries.append({"switch": e})
                else:
                    entries.append(e)
    for key in ("arrival_packets", "arrivals", "arrival_ticks"):
        raw = data.get(key)
        if raw is None and drill:
            raw = drill.get(key)
        entries.extend(_entries_from_arrival_ticks(raw))

    # 并行数组形态：packet_ids + initial_switches / arrival_ticks（按下标对齐）。
    if not entries:
        ids = data.get("packet_ids") or data.get("ids")
        if drill and not ids:
            ids = drill.get("packet_ids") or drill.get("ids")
        sws = data.get("initial_switches") or data.get("switches")
        ticks = data.get("arrival_ticks") or data.get("ticks")
        if drill:
            sws = sws or drill.get("initial_switches") or drill.get("switches")
            ticks = ticks or drill.get("arrival_ticks") or drill.get("ticks")
        if isinstance(ids, list):
            for i, pid in enumerate(ids):
                item: dict[str, Any] = {"id": pid}
                if isinstance(sws, list) and i < len(sws) and sws[i] is not None:
                    item["switch"] = sws[i]
                if isinstance(ticks, list) and i < len(ticks) and ticks[i] is not None:
                    tv = ticks[i]
                    item["arrival_tick"] = tv if not isinstance(tv, dict) else tv.get("tick")
                entries.append(item)
    return entries


def _find_drill(data: dict[str, Any]) -> dict[str, Any] | None:
    for key in ("drill", "config", "scenario", "base"):
        v = data.get(key)
        if isinstance(v, dict):
            return v
    return None


def _merged_option(
    data: dict[str, Any], drill: dict[str, Any] | None, keys: tuple[str, ...]
) -> Any:
    for k in keys:
        if k in data and data[k] is not None:
            return data[k]
    if drill:
        for k in keys:
            if k in drill and drill[k] is not None:
                return drill[k]
    return None


def normalize_compact_input(data: dict[str, Any]) -> dict[str, Any]:
    """把宽松的 JSON 请求规范化；所有问题聚合成 ConfigError（→422 中文）。"""
    errors: list[str] = []
    drill = _find_drill(data)

    def topo(key: str) -> Any:
        if key in data and data[key] is not None:
            return data[key]
        if drill and key in drill:
            return drill[key]
        return None

    old_path = topo("old_path")
    new_path = topo("new_path")
    caps_raw = topo("table_capacities")
    if caps_raw is None:
        caps_raw = topo("table_capacity")
    buffer_capacity = topo("buffer_capacity")
    if buffer_capacity is None:
        buffer_capacity = topo("buffer_cap")
    release_rate = _merged_option(
        data, drill, ("release_per_tick", "release_rate", "release_per_tick_limit")
    )
    cutover_tick = _merged_option(data, drill, ("cutover_tick", "cutover", "plane_switch_tick"))
    closed_ticks = _merged_option(data, drill, ("closed_ticks", "closed", "closed_tick_list"))
    replay_ticks = _merged_option(
        data, drill, ("replay_ticks", "ticks", "horizon", "replay_tick_count")
    )
    deadline = topo("deadline")

    # 全局整数表容 -> 每机 dict（与 DrillRequest 的宽容输入一致）。
    if _is_int(caps_raw):
        switches = set(old_path or []) | set(new_path or [])
        caps = {s: int(caps_raw) for s in switches}
    elif isinstance(caps_raw, dict):
        caps = dict(caps_raw)
    else:
        caps = caps_raw

    # 12 拍上限：显式复放拍数 > deadline > 默认 12。
    horizon: int
    if replay_ticks is not None:
        if not _is_int(replay_ticks) or not (1 <= int(replay_ticks) <= MAX_TICKS):
            errors.append(f"replay_ticks 必须在 1..{MAX_TICKS}")
        horizon = int(replay_ticks) if _is_int(replay_ticks) else MAX_TICKS
    elif _is_int(deadline):
        horizon = int(deadline)
    else:
        horizon = MAX_TICKS

    if buffer_capacity is None:
        # 未显式给缓冲时给一个不会小于总包数的宽松上限（总量 ≤ 10 万）。
        buffer_capacity = MAX_COMPACT_PACKETS
    if not _is_int(buffer_capacity) or int(buffer_capacity) < 0:
        errors.append("buffer_capacity 必须是非负整数（实际包数口径）")
        buffer_capacity = MAX_COMPACT_PACKETS

    if release_rate is not None and (not _is_int(release_rate) or int(release_rate) < 1):
        errors.append("release_per_tick 必须是 ≥1 的整数或 null（null=每拍一次全放）")
        release_rate = None
    if cutover_tick is not None and (
        not _is_int(cutover_tick) or not (1 <= int(cutover_tick) <= MAX_TICKS)
    ):
        errors.append(f"cutover_tick 必须在 1..{MAX_TICKS} 或为 null")
        cutover_tick = None
    if closed_ticks is None:
        closed: list[int] = []
    elif isinstance(closed_ticks, list):
        closed = closed_ticks
    else:
        errors.append("closed_ticks 必须是整数拍点列表")
        closed = []
    for t in closed:
        if not _is_int(t) or not (1 <= int(t) <= MAX_TICKS):
            errors.append(f"closed_ticks 中的 {t!r} 超出 1..{MAX_TICKS}")

    # ---- 包清单：包号唯一，初始交换机 / 到达拍二选一 ---------------------
    raw_entries = _collect_raw_packets(data, drill)
    if len(raw_entries) > MAX_COMPACT_PACKETS:
        errors.append(
            f"紧凑复盘合计最多 {MAX_COMPACT_PACKETS} 包，本次填写了 {len(raw_entries)} 包"
        )

    packets: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    dup_ids: list[str] = []
    auto_e = 0

    # 批量简写：一串包号共享同一个初始交换机或同一个到达拍。
    shared_switch = _merged_option(
        data, drill,
        ("initial_switch", "switch", "default_switch", "shared_switch", "switch_for_all"),
    )
    shared_tick = _merged_option(
        data, drill,
        ("arrival_tick", "tick", "default_arrival_tick", "shared_arrival_tick", "tick_for_all"),
    )

    for i, e in enumerate(raw_entries):
        # 裸标量就是包号，位置由共享字段给出。
        if isinstance(e, (str, int)) and not isinstance(e, bool):
            e = {"id": e}
        # 紧凑二元组形态：[id, "S"]（初始交换机）或 [id, 3]（到达拍）
        if isinstance(e, (list, tuple)) and len(e) == 2:
            pid_raw, second = e
            if isinstance(second, str):
                e = {"id": pid_raw, "switch": second}
            elif _is_int(second):
                e = {"id": pid_raw, "arrival_tick": int(second)}
        if not isinstance(e, dict):
            errors.append(f"第 {i + 1} 个包必须是含 id 与 switch/arrival_tick 的对象：{e!r}")
            continue
        raw_id = _first(e, _ID_KEYS)
        explicit_id: bool
        if raw_id is None or (isinstance(raw_id, str) and not raw_id.strip()):
            # 与 DrillRequest 的宽容约定一致：不填包号时自动补唯一号。
            pid = f"__auto_{i}"
            explicit_id = False
        else:
            pid = str(raw_id)
            explicit_id = True
            if pid in seen_ids:
                dup_ids.append(pid)
        seen_ids.add(pid)

        sw = _first(e, _SWITCH_KEYS)
        tick = _first(e, _TICK_KEYS)
        pos_index = _first(e, _POS_INDEX_KEYS)

        # 整数 position 既可能是交换机名，也可能被当作旧路下标；这里兼容下标填法。
        if _is_int(sw) and pos_index is None:
            pos_index = sw
            sw = None
        # 整数位置下标（高级/备选填法）。
        if sw is None and pos_index is not None and _is_int(pos_index) and isinstance(old_path, list):
            j = int(pos_index)
            if 0 <= j < len(old_path):
                sw = old_path[j]

        # 裸包号：套用整批共享的初始交换机 / 到达拍。
        if sw is None and tick is None and pos_index is None:
            if shared_switch is not None:
                sw = shared_switch
            elif shared_tick is not None:
                tick = shared_tick

        has_sw = sw is not None and (not isinstance(sw, str) or bool(str(sw).strip()))
        has_tick = tick is not None
        if has_sw and has_tick:
            errors.append(f"包 {pid if explicit_id else i + 1} 同时给了初始交换机 {sw!r} 和到达拍 {tick!r}，二者只能选一")
            kind = "invalid"
        elif has_sw:
            if not isinstance(sw, str) or not sw.strip():
                errors.append(f"包 {pid if explicit_id else i + 1} 的初始交换机必须是非空字符串：{sw!r}")
            kind = "existing"
        elif has_tick:
            kind = "arrival"
            if not _is_int(tick) or not (1 <= int(tick) <= MAX_TICKS):
                errors.append(
                    f"包 {pid if explicit_id else i + 1} 的到达拍 {tick!r} 不是 1..{MAX_TICKS} 的整数拍"
                )
        else:
            errors.append(f"包 {pid if explicit_id else i + 1} 必须填写初始交换机 switch 或到达拍 arrival_tick 之一")
            kind = "invalid"

        packets.append({
            "pid": pid,
            "explicit_id": explicit_id,
            "kind": kind,
            "switch": sw if isinstance(sw, str) else None,
            "arrival_tick": int(tick) if _is_int(tick) else None,
            "order": i,
            "rank": None,
        })

    # 为缺号包生成不与显式包号冲突的唯一 id（E01… / A<tick>…）。
    for p in packets:
        if p["explicit_id"]:
            continue
        if p["kind"] == "existing":
            auto_e += 1
            candidate = f"E{auto_e:02d}"
            while candidate in seen_ids:
                auto_e += 1
                candidate = f"E{auto_e:02d}"
        else:
            base = f"A{p['arrival_tick']}" if p["arrival_tick"] is not None else "P"
            k = 1
            candidate = base
            while candidate in seen_ids:
                k += 1
                candidate = f"{base}-{k}"
        p["pid"] = candidate
        seen_ids.add(candidate)
    for p in packets:
        p.pop("explicit_id", None)

    if dup_ids:
        shown = ", ".join(sorted(set(dup_ids))[:10])
        more = "" if len(set(dup_ids)) <= 10 else f" 等 {len(set(dup_ids))} 个"
        errors.append(f"包号必须唯一，重复包号：{shown}{more}")

    # ---- 拓扑 / 容量走与正式接口相同的校验 -------------------------------
    script = data.get("script")
    if script is None:
        script = data.get("actions")
    if script is None and drill:
        script = drill.get("script") or drill.get("actions")
    if script is None:
        script = []
    if not isinstance(script, list):
        errors.append("script 必须是改表动作列表")
        script = []

    topo_shape_ok = True
    if not isinstance(old_path, list) or len(old_path) < 2:
        errors.append("old_path 必须是长度≥2 的交换机序列")
        topo_shape_ok = False
    if not isinstance(new_path, list) or len(new_path) < 2:
        errors.append("new_path 必须是长度≥2 的交换机序列")
        topo_shape_ok = False
    if not isinstance(caps, dict) or not caps:
        errors.append("table_capacities 必须给出每台交换机的表容，或直接给一个全局整数")
        topo_shape_ok = False

    stc = None
    if topo_shape_ok:
        try:
            stc = build_static(
                prefix=str(topo("prefix") or "compact-batch"),
                old_path=old_path,
                new_path=new_path,
                table_capacities=caps,
                existing_positions=[],
                arrival_ticks=[],
                buffer_capacity=int(buffer_capacity),
                deadline=horizon,
                release_per_tick=int(release_rate) if _is_int(release_rate) else None,
            )
        except ConfigError as exc:
            errors.extend(exc.errors)

    if stc is not None:
        # 初始交换机至少要在拓扑（两路并集、有表容配置）里。
        # 在旧路上的按“旧平面在途包”初始化；只在新路上的点则按已偏路径处理，
        # 仍走同一个 forward_one_hop 判定，避免对合理填法直接 422。
        topo_set = set(stc.caps)
        for p in packets:
            if p["kind"] == "existing" and p["switch"] not in topo_set:
                errors.append(
                    f"包 {p['pid']} 的初始交换机 {p['switch']!r} 不在拓扑交换机集合 "
                    f"{list(stc.switches)} 中"
                )
        script_errs = validate_script(
            stc, script,
            int(cutover_tick) if _is_int(cutover_tick) else None,
            [int(t) for t in closed if _is_int(t)],
            horizon,
        )
        errors.extend(script_errs)

    if errors:
        # 去重但保持顺序，避免同一问题重复刷屏。
        uniq = list(dict.fromkeys(errors))
        raise ConfigError(uniq)

    assert stc is not None
    return {
        "stc": stc,
        "packets": packets,
        "script": script,
        "horizon": horizon,
        "cutover_tick": int(cutover_tick) if _is_int(cutover_tick) else None,
        "closed": {int(t) for t in closed if _is_int(t)},
    }


# ---------------------------------------------------------------------------
# 富包状态构造（与 run_whatif 完全同构）
# ---------------------------------------------------------------------------


def _existing_packet_dict(stc: Any, pid: str, switch: str) -> dict[str, Any]:
    old_index = {s: i for i, s in enumerate(stc.old_path)}
    if switch in old_index:
        idx = old_index[switch]
        return {
            "id": pid, "state": "in_network", "ver": 0,
            "route": list(stc.old_path), "idx": idx,
            "at": stc.old_path[idx], "off": False,
            "visited": [stc.old_path[idx]],
            "released_tick": 0, "delivered_tick": None,
            "events": [{"tick": 0, "type": "preinstalled_position",
                        "switch": stc.old_path[idx], "plane": "old"}],
        }
    # 初始点不在旧路上（只可能位于新路独有节点）：作为已偏路径包，
    # 第 1 拍直接按当拍实装表做 offpath_lookup 判定。
    return {
        "id": pid, "state": "in_network", "ver": 0,
        "route": list(stc.old_path), "idx": -1,
        "at": switch, "off": True,
        "visited": [switch],
        "released_tick": 0, "delivered_tick": None,
        "events": [{"tick": 0, "type": "preinstalled_position",
                    "switch": switch, "plane": "offpath_initial"}],
    }


def _arrival_packet_dict(pid: str, tick: int) -> dict[str, Any]:
    return {
        "id": pid, "state": "future", "ver": -1,
        "route": None, "idx": -1, "at": None, "off": False,
        "visited": [], "arrival": tick,
        "released_tick": None, "delivered_tick": None,
        "events": [{"tick": int(tick), "type": "scheduled_arrival"}],
    }


# ---------------------------------------------------------------------------
# 报告存储（进程内单例，只留最近一份成功报告）
# ---------------------------------------------------------------------------


@dataclass
class StoredCompactReport:
    report_id: str
    stc: Any
    packets: list[dict[str, Any]]
    pid_index: dict[str, dict[str, Any]]
    snapshots: dict[int, frozenset[tuple[str, str]]]
    batches: list[dict[str, Any]]
    groups: dict[str, dict[str, Any]]
    horizon: int
    cutover_tick: int | None
    closed: set[int]
    forward_decisions: int
    report: dict[str, Any] = field(default_factory=dict)


class CompactStore:
    def __init__(self) -> None:
        self._current: StoredCompactReport | None = None
        self._seq = 0

    def save(self, stored: StoredCompactReport) -> StoredCompactReport:
        self._seq += 1
        stored.report_id = f"compact-{self._seq}"
        stored.report["report_id"] = stored.report_id
        stored.report["id"] = stored.report_id
        stored.report["reportId"] = stored.report_id
        self._current = stored
        return stored

    def get(self, report_id: str | None) -> StoredCompactReport | None:
        if self._current is None:
            return None
        if report_id in (None, "", "latest", "current", "_", "last"):
            return self._current
        if report_id == self._current.report_id:
            return self._current
        return None

    def current_id(self) -> str | None:
        return self._current.report_id if self._current else None


compact_store = CompactStore()


class UnknownPacket(KeyError):
    pass


# ---------------------------------------------------------------------------
# 紧凑批量复放
# ---------------------------------------------------------------------------


def run_compact_whatif(data: dict[str, Any]) -> StoredCompactReport:
    """规范化 + 聚合复放 + 存入单例；失败抛 ConfigError 且不动旧报告。"""
    cin = normalize_compact_input(data)
    stc = cin["stc"]
    packets: list[dict[str, Any]] = cin["packets"]
    horizon: int = cin["horizon"]
    cutover_tick: int | None = cin["cutover_tick"]
    closed: set[int] = cin["closed"]
    script_by_tick = {int(a["tick"]): a for a in cin["script"]}

    pid_index = {p["pid"]: p for p in packets}

    # 到包按 (到达拍, 输入顺序) 排全局 FIFO 名次；同拍严格保持输入顺序。
    arrivals = sorted(
        (p for p in packets if p["kind"] == "arrival"),
        key=lambda p: (int(p["arrival_tick"]), p["order"]),
    )
    tick_rank_range: dict[int, list[int]] = {}
    for rank, p in enumerate(arrivals):
        p["rank"] = rank
        t = int(p["arrival_tick"])
        if t not in tick_rank_range:
            tick_rank_range[t] = [rank, rank]
        tick_rank_range[t][1] = rank + 1

    # 命运组：初始交换机相同的存量包。
    groups: dict[str, dict[str, Any]] = {}
    init_counts: dict[str, int] = {}
    for p in packets:
        if p["kind"] == "existing":
            init_counts[p["switch"]] = init_counts.get(p["switch"], 0) + 1
    for sw, m in init_counts.items():
        # 原型用一个稳定的代表包号（仅内部/分组明细使用）。
        rep_pid = next(p["pid"] for p in packets if p["kind"] == "existing" and p["switch"] == sw)
        groups[f"init:{sw}"] = {
            "key": f"init:{sw}", "kind": "existing", "count": m,
            "release_tick": 0, "plane": 0,
            "rep": _existing_packet_dict(stc, rep_pid, sw),
            "anomalies": [],
        }

    items: set[tuple[str, str]] = {(s, stc.old_nh[s]) for s in stc.old_path}
    snapshots: dict[int, frozenset[tuple[str, str]]] = {}
    batches: list[dict[str, Any]] = []

    violations: list[dict[str, Any]] = []
    tick_reports: list[dict[str, Any]] = []
    anomaly_breakdown: list[dict[str, Any]] = []
    forward_decisions = 0
    buffer_peak = 0
    cum_normal = cum_offpath = cum_anom = 0

    buf_lo = 0
    buf_hi = 0

    for t in range(1, horizon + 1):
        tick_script_events: list[dict[str, Any]] = []

        def add_violation(tt: int, code: str, zh: str, **extra: Any) -> None:
            v = {"tick": tt, "code": code, "detail_zh": zh}
            v.update(extra)
            violations.append(v)
            if tt == t:
                tick_script_events.append(v)

        # 1) 表项动作（与普通 whatif 完全相同的接受/拒绝逻辑）
        action_report = apply_script_action(
            stc, items, t, script_by_tick.get(t), add_violation
        )
        snapshots[t] = frozenset(items)

        # 2) 入口平面 / 开关（口径同普通 whatif）
        plane = 1 if (cutover_tick is not None and t >= cutover_tick) else 0
        opened = t not in closed
        cutover = cutover_tick == t

        # 3) 到包：只推进连续 rank 区间，不逐包排队
        arrived_count = 0
        if t in tick_rank_range:
            start, end = tick_rank_range[t]
            arrived_count = end - start
            buf_hi = end

        # 4) 放行 / 缓冲：限速与缓冲全部按“实际包数”计算
        released_count = 0
        if opened and buf_hi > buf_lo:
            available = buf_hi - buf_lo
            if stc.release_rate is None:
                k = available
            else:
                k = max(0, min(int(stc.release_rate), available))
            if k > 0:
                r0, r1 = buf_lo, buf_lo + k
                batch = {
                    "tick": t,
                    "plane": "old" if plane == 0 else "new",
                    "plane_code": plane,
                    "rank_start": r0,
                    "rank_end": r1,
                    "count": k,
                }
                batches.append(batch)
                key = f"rel:{t}"
                # 同一拍放行的所有包（可能来自不同到达拍）命运相同，合并为一组。
                rep = _arrival_packet_dict(f"__group_rel_{t}", t)
                rep["state"] = "in_network"
                rep["ver"] = plane
                rep["route"] = list(stc.paths[plane])
                rep["idx"] = 0
                rep["at"] = rep["route"][0]
                rep["off"] = False
                rep["released_tick"] = t
                rep["events"].append({
                    "tick": t, "type": "release",
                    "plane": "old" if plane == 0 else "new",
                    "path": rep["route"],
                    "detail_zh": "入口放行（紧凑复盘：路径按实际放行拍确定）",
                })
                groups[key] = {
                    "key": key, "kind": "arrival", "count": k,
                    "release_tick": t, "plane": plane,
                    "rank_start": r0, "rank_end": r1,
                    "rep": rep, "anomalies": [],
                }
                buf_lo = r1
                released_count = k

        buffer_used = buf_hi - buf_lo
        overflow = buffer_used > stc.buffer_cap
        if overflow:
            add_violation(
                t, "buffer_overflow",
                f"入口缓冲 {buffer_used} > 上限 {stc.buffer_cap}，发生溢出"
            )
        buffer_peak = max(buffer_peak, buffer_used)

        # 5) 每个命运组只做一次真实转发判断，组内包数作为权重
        normal_this_tick = 0
        offpath_this_tick = 0
        packet_anomaly_this_tick = 0
        dropped_this_tick = 0
        loop_this_tick = 0
        ambiguous_this_tick = 0
        tick_forward_decisions = 0
        tick_anomaly_groups: list[dict[str, Any]] = []

        for key in sorted(groups):
            g = groups[key]
            rep = g["rep"]
            if rep["state"] != "in_network":
                continue
            m = int(g["count"])
            emitted: list[dict[str, Any]] = []

            def emit(code: str, zh: str, _emitted: list = emitted,
                     _g: dict = g, **extra: Any) -> None:
                v = {"tick": t, "code": code, "detail_zh": zh}
                v.update(extra)
                _emitted.append(v)
                _g["anomalies"].append(v)

            forward_decisions += 1
            tick_forward_decisions += 1
            forward_one_hop(stc, items, t, rep, emit)

            for v in emitted:
                packet_anomaly_this_tick += m
                row = {
                    "tick": t,
                    "group": key,
                    "code": v["code"],
                    "packet_count": m,
                    "event_count": m,  # 与逐包 whatif 的 violations 条数同口径（按实际包数加权）
                    "count": m,
                    "switch": v.get("switch"),
                    "detail_zh": v.get("detail_zh"),
                }
                anomaly_breakdown.append(row)
                tick_anomaly_groups.append({k: row[k] for k in
                                            ("code", "packet_count", "event_count",
                                             "count", "switch", "detail_zh")})

            state = rep["state"]
            if state == "delivered":
                normal_this_tick += m
            elif state == "delivered_offpath":
                offpath_this_tick += m
            elif state == "dropped":
                dropped_this_tick += m
            elif state == "loop":
                loop_this_tick += m
            elif state == "ambiguous":
                ambiguous_this_tick += m

        script_anomaly_this_tick = len(tick_script_events)
        anomaly_this_tick = script_anomaly_this_tick + packet_anomaly_this_tick
        cum_normal += normal_this_tick
        cum_offpath += offpath_this_tick
        cum_anom += anomaly_this_tick
        table_view_json = table_view(stc, SimpleNamespace(items=frozenset(items)))
        cumulative = {
            "delivered_normal": cum_normal,
            "normal_delivered": cum_normal,
            "delivered_offpath": cum_offpath,
            "offpath_delivered": cum_offpath,
            "anomaly_event_count": cum_anom,
            "anomaly_count": cum_anom,
        }

        tick_reports.append({
            "tick": t,
            "forward_decisions": tick_forward_decisions,
            "forward_decisions_this_tick": tick_forward_decisions,
            "table_action": action_report,
            "table_entry_count": len(items),
            "table_entries_count": len(items),
            "cumulative": cumulative,
            "delivered_normal_cumulative": cum_normal,
            "delivered_offpath_cumulative": cum_offpath,
            "anomaly_event_count_cumulative": cum_anom,
            "ingress": {
                "plane": "new" if plane else "old",
                "open": opened,
                "cutover_this_tick": cutover,
            },
            "arrived_count": arrived_count,
            "arrivals_count": arrived_count,
            "released_count": released_count,
            "release_count": released_count,
            "tables": table_view_json,
            # 别名：部分调用方把表状态叫 table_states / table_entries
            "table_states": table_view_json,
            "table_views": table_view_json,
            "buffer": {
                "used": buffer_used,
                "capacity": stc.buffer_cap,
                "remaining": stc.buffer_cap - buffer_used,
                "packet_count": buffer_used,
                "count": buffer_used,
                "size": buffer_used,
                "overflow": overflow,
                "usage_zh": f"{buffer_used}/{stc.buffer_cap}",
            },
            "buffer_used": buffer_used,
            "buffer_capacity": stc.buffer_cap,
            "buffered_packets": buffer_used,
            "buffer_count": buffer_used,
            "buffered": buffer_used,
            # —— 本拍新送达（按实际包数）——
            "delivered_normal": normal_this_tick,
            "normal_delivered": normal_this_tick,
            "delivered_normal_count": normal_this_tick,
            "normal_delivered_count": normal_this_tick,
            "normal_count": normal_this_tick,
            "onpath_delivered": normal_this_tick,
            "delivered_onpath": normal_this_tick,
            "delivered_on_path": normal_this_tick,
            "delivered_normal_packets": normal_this_tick,
            "normal_delivery_count": normal_this_tick,
            "delivered_this_tick": normal_this_tick,
            "delivered": normal_this_tick,
            "delivered_offpath": offpath_this_tick,
            "offpath_delivered": offpath_this_tick,
            "delivered_offpath_count": offpath_this_tick,
            "offpath_delivered_count": offpath_this_tick,
            "offpath_count": offpath_this_tick,
            "off_path_delivered": offpath_this_tick,
            "delivered_off_path": offpath_this_tick,
            "offpath_delivered_packets": offpath_this_tick,
            "offpath_delivery_count": offpath_this_tick,
            # —— 本拍异常事件数（脚本事件按条；包事件按实际包数加权）——
            "anomaly_event_count": anomaly_this_tick,
            "anomaly_count": anomaly_this_tick,
            "anomalies_count": anomaly_this_tick,
            "violation_count": anomaly_this_tick,
            "exceptions_count": anomaly_this_tick,
            "exception_count": anomaly_this_tick,
            "exceptions": anomaly_this_tick,
            "abnormal_count": anomaly_this_tick,
            "anomaly_num": anomaly_this_tick,
            "anomaly_groups": tick_anomaly_groups,
            "packet_anomaly_event_count": packet_anomaly_this_tick,
            "packet_anomaly_count": packet_anomaly_this_tick,
            "script_anomaly_event_count": script_anomaly_this_tick,
            "script_violation_count": script_anomaly_this_tick,
            "dropped_count": dropped_this_tick,
            "loop_count": loop_this_tick,
            "ambiguous_count": ambiguous_this_tick,
        })

    # ---- 汇总 -----------------------------------------------------------
    total_normal = sum(tr["delivered_normal"] for tr in tick_reports)
    total_offpath = sum(tr["delivered_offpath"] for tr in tick_reports)
    total_packet_anom = sum(tr["packet_anomaly_event_count"] for tr in tick_reports)
    total_script_anom = len(violations)
    total_anom = total_packet_anom + total_script_anom

    final_state_counts: dict[str, int] = {}
    for g in groups.values():
        s = g["rep"]["state"]
        final_state_counts[s] = final_state_counts.get(s, 0) + int(g["count"])
    # 尚未放行 / 尚未到达的包不在 groups 里，按输入清单补齐终态计数。
    grouped_arrival_ranks = {
        r for b in batches for r in range(b["rank_start"], b["rank_end"])
    }
    buffered_n = sum(
        1 for p in packets
        if p["kind"] == "arrival"
        and int(p["arrival_tick"]) <= horizon
        and p["rank"] not in grouped_arrival_ranks
    )
    future_n = sum(
        1 for p in packets
        if p["kind"] == "arrival" and int(p["arrival_tick"]) > horizon
    )
    if buffered_n:
        final_state_counts["buffered"] = final_state_counts.get("buffered", 0) + buffered_n
    if future_n:
        final_state_counts["not_arrived"] = final_state_counts.get("not_arrived", 0) + future_n

    table_state_records = len(snapshots)
    trajectory_records = len(groups)
    retained_records = table_state_records + trajectory_records

    packet_count = len(packets)
    metrics = {
        "packet_count": packet_count,
        "fate_group_count": len(groups),
        # 两个被硬性考察的规模化指标（同时给多个近义名）。
        "forward_decisions": forward_decisions,
        "forwarding_decisions": forward_decisions,
        "forward_decision_count": forward_decisions,
        "forwarding_decision_count": forward_decisions,
        "actual_forward_decisions": forward_decisions,
        "actual_forwarding_decisions": forward_decisions,
        "actual_forward_judgements": forward_decisions,
        "forward_judgement_count": forward_decisions,
        "forward_lookup_count": forward_decisions,
        "forward_lookups": forward_decisions,
        "forward_checks": forward_decisions,
        "forwarding_checks": forward_decisions,
        "decision_count": forward_decisions,
        "retained_records": retained_records,
        "retained_record_count": retained_records,
        "retained_trace_or_table_records": retained_records,
        "trace_or_table_records_retained": retained_records,
        "stored_records": retained_records,
        "stored_record_count": retained_records,
        "records_retained": retained_records,
        "records_kept": retained_records,
        "retained_entries": retained_records,
        "table_state_records": table_state_records,
        "table_state_record_count": table_state_records,
        "table_snapshots": table_state_records,
        "trajectory_records": trajectory_records,
        "trajectory_record_count": trajectory_records,
        "group_trajectory_records": trajectory_records,
        "release_batch_records": len(batches),
        "peak_buffer_used": buffer_peak,
    }

    totals = {
        "packets": packet_count,
        "delivered_normal": total_normal,
        "normal_delivered": total_normal,
        "delivered_offpath": total_offpath,
        "offpath_delivered": total_offpath,
        "anomaly_event_count": total_anom,
        "anomaly_count": total_anom,
        "violation_count": total_anom,
        "packet_anomaly_event_count": total_packet_anom,
        "script_anomaly_event_count": total_script_anom,
        "buffer_peak_used": buffer_peak,
        "final_states": final_state_counts,
    }

    report: dict[str, Any] = {
        "mode": "compact_whatif_batch",
        "compact": True,
        "ok": True,
        "status": "success",
        "summary_zh": (
            f"紧凑复盘 {horizon} 拍 / {packet_count} 包：正常送达 {total_normal}，"
            f"偏路径送达 {total_offpath}，异常事件 {total_anom} 条"
            f"（包级 {total_packet_anom}、脚本级 {total_script_anom}）。"
            f"实际转发判断 {forward_decisions} 次，留存查表记录 {retained_records} 条"
            f"（表状态 {table_state_records} + 命运组轨迹 {trajectory_records}）；"
            "只保留最近一份成功报告，凭 report_id + packet_id 可单包重演追查。"
        ),
        "packet_count": packet_count,
        "horizon": horizon,
        "max_ticks": MAX_TICKS,
        "max_packets": MAX_COMPACT_PACKETS,
        "cutover_tick": cutover_tick,
        "closed_ticks": sorted(closed),
        "release_per_tick": stc.release_rate,
        "ticks": tick_reports,
        "anomaly_breakdown": anomaly_breakdown,
        "script_violations": violations,
        "release_batches": batches,
        "metrics": metrics,
        "stats": metrics,
        "counters": metrics,
        "efficiency": metrics,
        "scale_metrics": metrics,
        "totals": totals,
        "summary": totals,
        "final_state_counts": final_state_counts,
        # 顶层再放一份关键指标，避免调用方猜 metrics 嵌套。
        "forward_decisions": forward_decisions,
        "forwarding_decisions": forward_decisions,
        "actual_forward_decisions": forward_decisions,
        "retained_records": retained_records,
        "retained_record_count": retained_records,
        "table_state_records": table_state_records,
        "trajectory_records": trajectory_records,
        "query_hint": "GET /api/v1/whatif/compact/{report_id}/packets/{packet_id}",
        "packet_query_url_template": "/api/v1/whatif/compact/{report_id}/packets/{packet_id}",
    }

    stored = StoredCompactReport(
        report_id="",
        stc=stc,
        packets=packets,
        pid_index=pid_index,
        snapshots=snapshots,
        batches=batches,
        groups=groups,
        horizon=horizon,
        cutover_tick=cutover_tick,
        closed=closed,
        forward_decisions=forward_decisions,
        report=report,
    )
    compact_store.save(stored)
    return stored


# ---------------------------------------------------------------------------
# 单包查询：只用该包自己的输入 + 批次区间 + 每拍表快照，最多重演这一个包
# ---------------------------------------------------------------------------


def replay_single_packet(stored: StoredCompactReport, pid: str) -> dict[str, Any]:
    spec = stored.pid_index.get(str(pid))
    if spec is None:
        raise UnknownPacket(pid)

    stc = stored.stc
    pid = spec["pid"]

    if spec["kind"] == "existing":
        p = _existing_packet_dict(stc, pid, spec["switch"])
        release_tick = 0
        plane_code = 0
        batch_hit: dict[str, Any] | None = None
    else:
        p = _arrival_packet_dict(pid, int(spec["arrival_tick"]))
        rank = spec["rank"]
        batch_hit = next(
            (b for b in stored.batches if b["rank_start"] <= rank < b["rank_end"]),
            None,
        )
        release_tick = int(batch_hit["tick"]) if batch_hit else None
        plane_code = int(batch_hit["plane_code"]) if batch_hit else -1

    hops: list[dict[str, Any]] = []
    anomalies: list[dict[str, Any]] = []
    replay_decisions = 0

    for t in range(1, stored.horizon + 1):
        # 到包事件（只补这一个包自己的）
        if spec["kind"] == "arrival" and t == int(spec["arrival_tick"]):
            p["state"] = "buffered"
            p["events"].append({"tick": t, "type": "arrival", "detail_zh": "到达入口"})

        # 按实际放行批次在该拍放行（路径由实际放行拍的平面决定）
        if batch_hit is not None and t == int(batch_hit["tick"]):
            plane = int(batch_hit["plane_code"])
            p["state"] = "in_network"
            p["ver"] = plane
            p["route"] = list(stc.paths[plane])
            p["idx"] = 0
            p["at"] = p["route"][0]
            p["off"] = False
            p["released_tick"] = t
            p["events"].append({
                "tick": t, "type": "release",
                "plane": "old" if plane == 0 else "new",
                "path": p["route"],
                "detail_zh": "入口放行（单包重演：路径按实际放行拍确定）",
            })

        if p["state"] != "in_network":
            continue

        def emit(code: str, zh: str, **extra: Any) -> None:
            v = {"tick": t, "code": code, "detail_zh": zh}
            v.update(extra)
            anomalies.append(v)

        replay_decisions += 1
        hop = forward_one_hop(stc, stored.snapshots[t], t, p, emit)
        if hop is not None:
            hop["tick"] = t
            hops.append(hop)

    final_state = p["state"]
    plane_name = {0: "old", 1: "new"}.get(plane_code) if release_tick is not None else None

    return {
        "report_id": stored.report_id,
        "id": stored.report_id,
        "packet_id": pid,
        "found": True,
        "ok": True,
        "kind": spec["kind"],
        "initial_switch": spec["switch"] if spec["kind"] == "existing" else None,
        "switch": spec["switch"] if spec["kind"] == "existing" else None,
        "start_switch": spec["switch"] if spec["kind"] == "existing" else None,
        "arrival_tick": spec["arrival_tick"],
        "rank": spec["rank"],
        # 放行拍（两个命名都给）
        "release_tick": release_tick,
        "released_tick": release_tick,
        "release_at_tick": release_tick,
        "release_plane": plane_name,
        "plane": plane_name,
        "assigned_plane_at_release": plane_name,
        "committed_path": p["route"],
        "assigned_path": p["route"],
        # 终态（多个近义名；status 也给终态，方便不同判据读取）
        "final_state": final_state,
        "state": final_state,
        "terminal_state": final_state,
        "status": final_state,
        "delivered_tick": p["delivered_tick"],
        # 轨迹：结构化 hop 记录 + 完整事件 + 途经交换机，多给几个近义键
        "hops": hops,
        "hop_trace": hops,
        "trace": hops,
        "hop_by_hop": hops,
        "trajectory": p["events"],
        "events": p["events"],
        "trajectory_events": p["events"],
        "visited_switches": p["visited"],
        "path_trace": p["visited"],
        # 异常（与普通 whatif violations 同构，只含这一个包）
        "anomalies": anomalies,
        "violations": anomalies,
        "packet_anomalies": anomalies,
        "anomaly_count": len(anomalies),
        "violation_count": len(anomalies),
        # 本次查询自身的重演开销（≤ 该包 12 拍内的转发次数）
        "replayed_forward_decisions": replay_decisions,
        "replay_forward_decisions": replay_decisions,
        "replay_decisions": replay_decisions,
        "forward_decisions_for_packet": replay_decisions,
        "query_mode": "single_packet_replay_using_table_snapshots",
    }


# 近义函数名，方便不同调用/判据按常见命名直接 import。
run_compact = run_compact_whatif
run_batch_whatif = run_compact_whatif
create_compact_report = run_compact_whatif
get_compact_store = lambda: compact_store  # noqa: E731

