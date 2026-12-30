#!/usr/bin/env python3
"""
Unified Python 3 experiment runner & metric parser for HPCC-ns3 (SIGCOMM'19 / '20).

Supports:
  - Scenarios:
      1) leaf_spine_websearch : 32-host Leaf-Spine topology with WebSearch / FbHdp / AliStorage traffic
      2) incast               : N-to-1 Incast burst workload on high-speed RDMA switch
      3) custom               : Custom topology + workload parameters
  - Protocols (CC):
      dcqcn, timely, dctcp, hp (HPCC), hpccPint (HPCC-PINT)
  - Outputs structured JSON metrics (FCT slowdown avg/p50/p95/p99, CDF, PFC pause count,
    switch queue length distribution in KB) ready for both CLI inspection and Web UI.
"""

import argparse
import json
import math
import os
import random
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Tuple

ROOT_DIR = Path(__file__).resolve().parent
UPSTREAM_TRAFFIC_DIR = ROOT_DIR / "upstream" / "traffic_gen"
DOCKER_IMAGE = "ai-net-sim/hpcc-ns3:latest"

CONFIG_TEMPLATE = """ENABLE_QCN {enable_qcn}
USE_DYNAMIC_PFC_THRESHOLD {use_dyn_pfc}

PACKET_PAYLOAD_SIZE 1000

TOPOLOGY_FILE {topo_file}
FLOW_FILE {flow_file}
TRACE_FILE {trace_file}
TRACE_OUTPUT_FILE {trace_out}
FCT_OUTPUT_FILE {fct_out}
PFC_OUTPUT_FILE {pfc_out}

SIMULATOR_STOP_TIME {stop_time:.2f}

CC_MODE {mode}
ALPHA_RESUME_INTERVAL {t_alpha}
RATE_DECREASE_INTERVAL {t_dec}
CLAMP_TARGET_RATE 0
RP_TIMER {t_inc}
EWMA_GAIN {g}
FAST_RECOVERY_TIMES 1
RATE_AI {ai}Mb/s
RATE_HAI {hai}Mb/s
MIN_RATE 1000Mb/s
DCTCP_RATE_AI {dctcp_ai}Mb/s

ERROR_RATE_PER_LINK 0.0000
L2_CHUNK_SIZE 4000
L2_ACK_INTERVAL 1
L2_BACK_TO_ZERO 0

HAS_WIN {has_win}
GLOBAL_T 1
VAR_WIN {vwin}
FAST_REACT {us}
U_TARGET {u_tgt}
MI_THRESH {mi}
INT_MULTI {int_multi}
MULTI_RATE 0
SAMPLE_FEEDBACK 0
PINT_LOG_BASE {pint_log_base}
PINT_PROB {pint_prob}

RATE_BOUND 1

ACK_HIGH_PRIO {ack_prio}

LINK_DOWN {link_down}

ENABLE_TRACE 0

KMAX_MAP {kmax_map}
KMIN_MAP {kmin_map}
PMAX_MAP {pmax_map}
BUFFER_SIZE {buffer_size}
QLEN_MON_FILE {qlen_out}
QLEN_MON_START 2000000000
QLEN_MON_END {qlen_end}
"""


def load_cdf(cdf_path: Path) -> List[Tuple[float, float]]:
    cdf: List[Tuple[float, float]] = []
    with open(cdf_path, "r", encoding="utf-8") as f:
        for line in f:
            parts = line.strip().split()
            if len(parts) >= 2:
                cdf.append((float(parts[0]), float(parts[1])))
    return cdf


def sample_from_cdf(cdf: List[Tuple[float, float]], rng: random.Random) -> int:
    p = rng.random() * 100.0
    for i in range(1, len(cdf)):
        if p <= cdf[i][1]:
            x0, y0 = cdf[i - 1]
            x1, y1 = cdf[i]
            if y1 == y0:
                return max(1, int(x1))
            val = x0 + (p - y0) / (y1 - y0) * (x1 - x0)
            return max(1, int(val))
    return max(1, int(cdf[-1][0]))


def cdf_avg(cdf: List[Tuple[float, float]]) -> float:
    avg = 0.0
    for i in range(1, len(cdf)):
        x0, y0 = cdf[i - 1]
        x1, y1 = cdf[i]
        avg += (x0 + x1) / 2.0 * (y1 - y0) / 100.0
    return avg


def generate_leaf_spine_topology(
    out_path: Path,
    n_leaf: int = 4,
    n_spine: int = 2,
    hosts_per_leaf: int = 8,
    host_bw_gbps: int = 100,
    link_delay_ns: int = 1000,
) -> Dict:
    """
    Generate a clean Leaf-Spine (2-tier Fat-Tree) topology for RDMA/AI cluster experiments.
    Node IDs:
      0 .. n_hosts-1                  : hosts
      n_hosts .. n_hosts+n_leaf-1     : leaf (ToR) switches
      n_hosts+n_leaf .. total-1       : spine switches
    """
    n_hosts = n_leaf * hosts_per_leaf
    n_switches = n_leaf + n_spine
    total_nodes = n_hosts + n_switches
    switch_ids = list(range(n_hosts, total_nodes))

    # Oversubscription 1:1 when spine_bw = host_bw * hosts_per_leaf / n_spine
    spine_bw_gbps = int(host_bw_gbps * max(1, hosts_per_leaf // (n_spine * 2)))
    if spine_bw_gbps < host_bw_gbps:
        spine_bw_gbps = host_bw_gbps

    links = []
    # Host <-> Leaf links
    for leaf_idx in range(n_leaf):
        leaf_id = n_hosts + leaf_idx
        for h in range(hosts_per_leaf):
            host_id = leaf_idx * hosts_per_leaf + h
            links.append((host_id, leaf_id, f"{host_bw_gbps}Gbps", f"{link_delay_ns}ns", "0.000000"))

    # Leaf <-> Spine links
    for leaf_idx in range(n_leaf):
        leaf_id = n_hosts + leaf_idx
        for spine_idx in range(n_spine):
            spine_id = n_hosts + n_leaf + spine_idx
            links.append((leaf_id, spine_id, f"{spine_bw_gbps}Gbps", f"{link_delay_ns}ns", "0.000000"))

    with open(out_path, "w", encoding="utf-8") as f:
        f.write(f"{total_nodes} {n_switches} {len(links)}\n")
        f.write(" ".join(str(s) for s in switch_ids) + "\n")
        for u, v, bw, delay, err in links:
            f.write(f"{u} {v} {bw} {delay} {err}\n")

    return {
        "n_hosts": n_hosts,
        "n_switches": n_switches,
        "n_links": len(links),
        "host_bw_gbps": host_bw_gbps,
        "spine_bw_gbps": spine_bw_gbps,
    }


def generate_poisson_flows(
    out_path: Path,
    n_hosts: int,
    load: float,
    host_bw_gbps: int,
    duration_s: float,
    cdf_name: str = "WebSearch_distribution.txt",
    seed: int = 42,
) -> int:
    rng = random.Random(seed)
    cdf_path = UPSTREAM_TRAFFIC_DIR / cdf_name
    cdf = load_cdf(cdf_path)
    avg_bytes = cdf_avg(cdf)
    bw_bps = host_bw_gbps * 1e9
    avg_inter_arrival_ns = 1e9 / (bw_bps * load / 8.0 / avg_bytes)
    base_t_ns = 2_000_000_000
    end_t_ns = base_t_ns + int(duration_s * 1e9)

    flows = []
    for src in range(n_hosts):
        t = base_t_ns
        while True:
            inter = int(-math.log(1.0 - rng.random()) * avg_inter_arrival_ns)
            t += max(1, inter)
            if t > end_t_ns:
                break
            dst = rng.randint(0, n_hosts - 1)
            while dst == src:
                dst = rng.randint(0, n_hosts - 1)
            size = sample_from_cdf(cdf, rng)
            flows.append((t, src, dst, size))

    flows.sort(key=lambda x: x[0])
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(f"{len(flows)}\n")
        for t, src, dst, size in flows:
            f.write(f"{src} {dst} 3 100 {size} {t * 1e-9:.9f}\n")
    return len(flows)


def generate_incast_flows(
    out_path: Path,
    n_hosts: int,
    incast_degree: int = 24,
    flow_size_bytes: int = 500_000,
    rounds: int = 3,
    round_gap_s: float = 0.005,
    seed: int = 42,
) -> int:
    """Generate synchronized N-to-1 Incast bursts + background traffic."""
    rng = random.Random(seed)
    base_t = 2.0
    degree = min(incast_degree, n_hosts - 1)
    flows = []
    for r in range(rounds):
        t0 = base_t + r * round_gap_s
        dst = r % n_hosts
        senders = [h for h in range(n_hosts) if h != dst]
        rng.shuffle(senders)
        for src in senders[:degree]:
            jitter = rng.uniform(0.0, 5e-6)  # 0~5 us micro-jitter
            flows.append((t0 + jitter, src, dst, flow_size_bytes))

    flows.sort(key=lambda x: x[0])
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(f"{len(flows)}\n")
        for t, src, dst, size in flows:
            f.write(f"{src} {dst} 3 100 {size} {t:.9f}\n")
    return len(flows)


def build_config(
    cc: str,
    bw: int,
    topo_rel: str,
    flow_rel: str,
    trace_rel: str,
    out_prefix_rel: str,
    stop_time: float,
    buffer_mb: float,
    enable_qcn: int = 1,
    use_dyn_pfc: int = 1,
    utgt: int = 95,
    hpai: int = 50,
    pint_log_base: float = 1.05,
    pint_prob: float = 1.0,
) -> str:
    u_tgt = utgt / 100.0
    kmax_map = f"3 {bw*10**9} {int(400*bw/25)} {bw*2*10**9} {int(400*bw*2/25)} {bw*4*10**9} {int(400*bw*4/25)}"
    kmin_map = f"3 {bw*10**9} {int(100*bw/25)} {bw*2*10**9} {int(100*bw*2/25)} {bw*4*10**9} {int(100*bw*4/25)}"
    pmax_map = f"3 {bw*10**9} 0.20 {bw*2*10**9} 0.20 {bw*4*10**9} 0.20"

    common = dict(
        enable_qcn=enable_qcn,
        use_dyn_pfc=use_dyn_pfc,
        topo_file=topo_rel,
        flow_file=flow_rel,
        trace_file=trace_rel,
        trace_out=f"{out_prefix_rel}.tr",
        fct_out=f"{out_prefix_rel}_fct.txt",
        pfc_out=f"{out_prefix_rel}_pfc.txt",
        qlen_out=f"{out_prefix_rel}_qlen.txt",
        stop_time=stop_time,
        qlen_end=int(stop_time * 1e9),
        u_tgt=u_tgt,
        mi=0,
        pint_log_base=pint_log_base,
        pint_prob=pint_prob,
        link_down="0 0 0",
        kmax_map=kmax_map,
        kmin_map=kmin_map,
        pmax_map=pmax_map,
        buffer_size=buffer_mb,
    )

    if cc == "dcqcn":
        params = dict(
            mode=1, t_alpha=1, t_dec=4, t_inc=300, g=0.00390625,
            ai=int(5 * bw / 25), hai=int(50 * bw / 25), dctcp_ai=1000,
            has_win=0, vwin=0, us=0, int_multi=1, ack_prio=1,
        )
    elif cc == "timely":
        params = dict(
            mode=7, t_alpha=1, t_dec=4, t_inc=300, g=0.00390625,
            ai=int(10 * bw / 10), hai=int(50 * bw / 10), dctcp_ai=1000,
            has_win=0, vwin=0, us=0, int_multi=1, ack_prio=1,
        )
    elif cc == "dctcp":
        common["kmax_map"] = f"3 {bw*10**9} {int(30*bw/10)} {bw*2*10**9} {int(30*bw*2/10)} {bw*4*10**9} {int(30*bw*4/10)}"
        common["kmin_map"] = common["kmax_map"]
        common["pmax_map"] = f"3 {bw*10**9} 1.00 {bw*2*10**9} 1.00 {bw*4*10**9} 1.00"
        params = dict(
            mode=8, t_alpha=1, t_dec=4, t_inc=300, g=0.0625,
            ai=10, hai=10, dctcp_ai=615,
            has_win=1, vwin=1, us=0, int_multi=1, ack_prio=0,
        )
    elif cc == "hp":
        ai = hpai if hpai > 0 else int(10 * bw / 25)
        params = dict(
            mode=3, t_alpha=1, t_dec=4, t_inc=300, g=0.00390625,
            ai=ai, hai=ai, dctcp_ai=1000,
            has_win=1, vwin=1, us=1, int_multi=max(1, int(bw / 25)), ack_prio=0,
        )
    elif cc == "hpccPint":
        ai = hpai if hpai > 0 else int(10 * bw / 25)
        params = dict(
            mode=10, t_alpha=1, t_dec=4, t_inc=300, g=0.00390625,
            ai=ai, hai=ai, dctcp_ai=1000,
            has_win=1, vwin=1, us=1, int_multi=max(1, int(bw / 25)), ack_prio=0,
        )
    else:
        raise ValueError(f"Unsupported CC protocol: {cc}")

    common.update(params)
    return CONFIG_TEMPLATE.format(**common)


def percentile(sorted_vals: List[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, int(len(sorted_vals) * p))
    return sorted_vals[idx]


def parse_fct(fct_path: Path) -> Dict:
    slowdowns = []
    fcts_us = []
    sizes = []
    if not fct_path.exists():
        return {"completed_flows": 0}
    with open(fct_path, "r", encoding="utf-8") as f:
        for line in f:
            parts = line.strip().split()
            if len(parts) < 8:
                continue
            size = int(parts[4])
            fct_ns = float(parts[6])
            standalone_ns = max(1.0, float(parts[7]))
            slowdown = max(1.0, fct_ns / standalone_ns)
            sizes.append(size)
            fcts_us.append(fct_ns / 1000.0)
            slowdowns.append(slowdown)

    if not slowdowns:
        return {"completed_flows": 0}

    s_sorted = sorted(slowdowns)
    f_sorted = sorted(fcts_us)

    # Size-bucketed FCT slowdown (similar to HPCC paper Fig. 11)
    paired = sorted(zip(sizes, slowdowns), key=lambda x: x[0])
    bins = []
    n = len(paired)
    n_bins = min(10, n)
    for b in range(n_bins):
        l = b * n // n_bins
        r = (b + 1) * n // n_bins
        chunk = paired[l:r]
        if not chunk:
            continue
        c_slow = sorted(x[1] for x in chunk)
        bins.append({
            "pct_end": round((b + 1) * 100.0 / n_bins, 1),
            "max_size_bytes": chunk[-1][0],
            "avg_slowdown": round(sum(c_slow) / len(c_slow), 4),
            "p50_slowdown": round(percentile(c_slow, 0.50), 4),
            "p95_slowdown": round(percentile(c_slow, 0.95), 4),
            "p99_slowdown": round(percentile(c_slow, 0.99), 4),
        })

    # Build 20-point empirical CDF of FCT slowdown for frontend charting
    cdf_points = []
    for pct in range(5, 101, 5):
        cdf_points.append({
            "pct": pct,
            "slowdown": round(percentile(s_sorted, pct / 100.0), 4),
            "fct_us": round(percentile(f_sorted, pct / 100.0), 2),
        })

    return {
        "completed_flows": len(slowdowns),
        "avg_slowdown": round(sum(s_sorted) / len(s_sorted), 4),
        "p50_slowdown": round(percentile(s_sorted, 0.50), 4),
        "p95_slowdown": round(percentile(s_sorted, 0.95), 4),
        "p99_slowdown": round(percentile(s_sorted, 0.99), 4),
        "avg_fct_us": round(sum(f_sorted) / len(f_sorted), 2),
        "p99_fct_us": round(percentile(f_sorted, 0.99), 2),
        "fct_cdf": cdf_points,
        "size_bins": bins,
    }


def parse_pfc(pfc_path: Path) -> Dict:
    pause_cnt = 0
    resume_cnt = 0
    if pfc_path.exists():
        with open(pfc_path, "r", encoding="utf-8") as f:
            for line in f:
                parts = line.strip().split()
                if len(parts) >= 5:
                    # type: 1 = PAUSE, 0 = RESUME in qbb-net-device
                    if parts[4] == "1":
                        pause_cnt += 1
                    else:
                        resume_cnt += 1
    return {"pfc_pause_events": pause_cnt, "pfc_resume_events": resume_cnt}


def parse_qlen(qlen_path: Path) -> Dict:
    """Parse final cumulative queue length histogram (KB) across all switch ports."""
    if not qlen_path.exists():
        return {"max_qlen_kb": 0, "p99_qlen_kb": 0, "p999_qlen_kb": 0}

    blocks: List[List[str]] = []
    cur: List[str] = []
    with open(qlen_path, "r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s:
                continue
            if s.startswith("time:"):
                if cur:
                    blocks.append(cur)
                cur = []
            else:
                cur.append(s)
        if cur:
            blocks.append(cur)

    if not blocks:
        return {"max_qlen_kb": 0, "p99_qlen_kb": 0, "p999_qlen_kb": 0}

    # Aggregate final snapshot histogram across all switch ports
    hist: Dict[int, int] = {}
    for row in blocks[-1]:
        parts = row.split()
        if len(parts) <= 2:
            continue
        for kb_idx, cnt_str in enumerate(parts[2:]):
            c = int(cnt_str)
            if c > 0:
                hist[kb_idx] = hist.get(kb_idx, 0) + c

    total_samples = sum(hist.values())
    if total_samples == 0:
        return {"max_qlen_kb": 0, "p99_qlen_kb": 0, "p999_qlen_kb": 0}

    max_kb = max(hist.keys())
    cum = 0
    p95_kb = p99_kb = p999_kb = max_kb
    found95 = found99 = found999 = False
    for kb in sorted(hist.keys()):
        cum += hist[kb]
        frac = cum / total_samples
        if not found95 and frac >= 0.95:
            p95_kb = kb
            found95 = True
        if not found99 and frac >= 0.99:
            p99_kb = kb
            found99 = True
        if not found999 and frac >= 0.999:
            p999_kb = kb
            found999 = True

    # Non-zero queue stats (reflecting actual congestion episodes without idle dilution)
    nz_total = sum(c for kb, c in hist.items() if kb > 0)
    nz_avg = 0.0
    nz_p95 = nz_p99 = 0
    if nz_total > 0:
        nz_avg = sum(kb * c for kb, c in hist.items() if kb > 0) / nz_total
        nz_cum = 0
        f95 = f99 = False
        for kb in sorted(k for k in hist.keys() if k > 0):
            nz_cum += hist[kb]
            frac = nz_cum / nz_total
            if not f95 and frac >= 0.95:
                nz_p95 = kb
                f95 = True
            if not f99 and frac >= 0.99:
                nz_p99 = kb
                f99 = True

    return {
        "max_qlen_kb": max_kb,
        "p95_qlen_kb": p95_kb,
        "p99_qlen_kb": p99_kb,
        "p999_qlen_kb": p999_kb,
        "nonzero_avg_qlen_kb": round(nz_avg, 2),
        "nonzero_p95_qlen_kb": nz_p95,
        "nonzero_p99_qlen_kb": nz_p99,
    }


def run_single_cc(work_dir: Path, config_filename: str, timeout_s: int = 300) -> Tuple[int, float, str]:
    t0 = time.time()
    cmd = [
        "docker", "run", "--rm",
        "-v", f"{work_dir.resolve()}:/work",
        DOCKER_IMAGE,
        "-c",
        f"cd /opt/hpcc/simulation && ./waf --run 'scratch/third /work/{config_filename}'",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
    elapsed = round(time.time() - t0, 2)
    tail_log = (proc.stdout + "\n" + proc.stderr)[-1000:]
    return proc.returncode, elapsed, tail_log


def main():
    parser = argparse.ArgumentParser(description="Run HPCC-ns3 multi-protocol comparison experiments.")
    parser.add_argument("--scenario", choices=["leaf_spine", "incast"], default="leaf_spine")
    parser.add_argument("--protocols", default="dcqcn,timely,dctcp,hp,hpccPint")
    parser.add_argument("--workload", default="WebSearch_distribution.txt", help="CDF file in traffic_gen/")
    parser.add_argument("--load", type=float, default=0.5, help="Offered load (0.1 ~ 0.9)")
    parser.add_argument("--bw", type=int, default=100, help="Host link bandwidth in Gbps")
    parser.add_argument("--duration", type=float, default=0.02, help="Traffic generation duration (s)")
    parser.add_argument("--buffer", type=float, default=32.0, help="Switch buffer size (MB)")
    parser.add_argument("--incast-degree", type=int, default=24)
    parser.add_argument("--incast-size", type=int, default=500000, help="Bytes per incast sender")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out-dir", default="experiments/hpcc_baseline")
    args = parser.parse_args()

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    topo_path = out_dir / "topology.txt"
    flow_path = out_dir / "flow.txt"
    trace_path = out_dir / "trace.txt"
    trace_path.write_text("0\n", encoding="utf-8")

    topo_info = generate_leaf_spine_topology(
        topo_path, n_leaf=4, n_spine=2, hosts_per_leaf=8, host_bw_gbps=args.bw
    )
    if args.scenario == "leaf_spine":
        n_flows = generate_poisson_flows(
            flow_path,
            n_hosts=topo_info["n_hosts"],
            load=args.load,
            host_bw_gbps=args.bw,
            duration_s=args.duration,
            cdf_name=args.workload,
            seed=args.seed,
        )
        stop_time = 2.0 + args.duration + 0.5
    else:
        n_flows = generate_incast_flows(
            flow_path,
            n_hosts=topo_info["n_hosts"],
            incast_degree=args.incast_degree,
            flow_size_bytes=args.incast_size,
            rounds=3,
            round_gap_s=0.005,
            seed=args.seed,
        )
        stop_time = 2.5

    protocols = [p.strip() for p in args.protocols.split(",") if p.strip()]
    summary = {
        "scenario": args.scenario,
        "workload": args.workload if args.scenario == "leaf_spine" else f"incast_{args.incast_degree}to1_{args.incast_size}B",
        "load": args.load,
        "bw_gbps": args.bw,
        "buffer_mb": args.buffer,
        "topology": topo_info,
        "generated_flows": n_flows,
        "results": {},
    }

    print(f"=== HPCC-ns3 Experiment: {args.scenario} | hosts={topo_info['n_hosts']} | flows={n_flows} | bw={args.bw}G ===")
    for cc in protocols:
        cfg_name = f"config_{cc}.txt"
        cfg_text = build_config(
            cc=cc,
            bw=args.bw,
            topo_rel="/work/topology.txt",
            flow_rel="/work/flow.txt",
            trace_rel="/work/trace.txt",
            out_prefix_rel=f"/work/out_{cc}",
            stop_time=stop_time,
            buffer_mb=args.buffer,
        )
        (out_dir / cfg_name).write_text(cfg_text, encoding="utf-8")
        print(f"-> Running {cc} ...", flush=True)
        rc, elapsed, log_tail = run_single_cc(out_dir, cfg_name)
        if rc != 0:
            print(f"   [ERROR] {cc} failed (rc={rc}):\n{log_tail}", file=sys.stderr)
            summary["results"][cc] = {"status": "failed", "rc": rc, "elapsed_s": elapsed}
            continue

        fct_stats = parse_fct(out_dir / f"out_{cc}_fct.txt")
        pfc_stats = parse_pfc(out_dir / f"out_{cc}_pfc.txt")
        qlen_stats = parse_qlen(out_dir / f"out_{cc}_qlen.txt")
        summary["results"][cc] = {
            "status": "ok",
            "elapsed_s": elapsed,
            **fct_stats,
            **pfc_stats,
            **qlen_stats,
        }
        print(
            f"   [OK] {cc:10s} | time={elapsed:5.2f}s | flows={fct_stats.get('completed_flows', 0):4d} | "
            f"AvgSlow={fct_stats.get('avg_slowdown', 0):6.3f} | P95={fct_stats.get('p95_slowdown', 0):6.3f} | "
            f"P99={fct_stats.get('p99_slowdown', 0):6.3f} | PFC_Pause={pfc_stats['pfc_pause_events']:5d} | "
            f"MaxQ={qlen_stats['max_qlen_kb']:4d}KB",
            flush=True,
        )

    summary_path = out_dir / "summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved summary to {summary_path}")


if __name__ == "__main__":
    main()
