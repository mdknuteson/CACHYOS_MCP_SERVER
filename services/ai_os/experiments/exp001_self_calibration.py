#!/usr/bin/env python3
"""
Experiment #001: Self-Calibration of the AI_OS Computational Substrate
Measures:
  1. Dual-Xeon BLAS FP64 DGEMM throughput (4096x4096 GFLOPS)
  2. Polars + DuckDB analytical throughput on 5,000,000 rows + Parquet roundtrip on /mnt/nvme-fast
  3. /mnt/nvme-fast XFS racecar sequential write/read MB/s & random 4K IOPS
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import duckdb
import numpy as np
import polars as pl

SCRATCH = Path("/mnt/nvme-fast/scratch/exp001_tmp")
SCRATCH.mkdir(parents=True, exist_ok=True)


def bench_dgemm(n: int = 4096, repeats: int = 3) -> dict:
    rng = np.random.default_rng(42)
    a = rng.standard_normal((n, n), dtype=np.float64)
    b = rng.standard_normal((n, n), dtype=np.float64)
    # Warmup
    _ = a @ b
    times = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        c = a @ b
        times.append(time.perf_counter() - t0)
        assert c.shape == (n, n)
    best = min(times)
    flops = 2.0 * (n**3)
    return {
        "dgemm_n": n,
        "dgemm_best_sec": round(best, 4),
        "dgemm_gflops": round((flops / best) / 1e9, 2),
    }


def bench_analytics(rows: int = 5_000_000) -> dict:
    pq_path = SCRATCH / "bench_5m.parquet"
    t0 = time.perf_counter()
    rng = np.random.default_rng(7)
    df = pl.DataFrame({
        "group_id": rng.integers(0, 1000, size=rows, dtype=np.int32),
        "x": rng.standard_normal(rows).astype(np.float64),
        "y": rng.standard_normal(rows).astype(np.float64),
    })
    t_gen = time.perf_counter() - t0

    t1 = time.perf_counter()
    df.write_parquet(pq_path)
    t_pq_write = time.perf_counter() - t1

    t2 = time.perf_counter()
    agg = (
        pl.scan_parquet(pq_path)
        .group_by("group_id")
        .agg([pl.col("x").mean().alias("mx"), (pl.col("x") * pl.col("y")).sum().alias("dot")])
        .collect()
    )
    t_polars = time.perf_counter() - t2

    t3 = time.perf_counter()
    con = duckdb.connect()
    res = con.execute(
        f"SELECT group_id, AVG(x), SUM(x*y) FROM read_parquet('{pq_path}') GROUP BY group_id"
    ).fetchall()
    t_duckdb = time.perf_counter() - t3
    con.close()

    pq_mb = pq_path.stat().st_size / (1024 * 1024)
    pq_path.unlink(missing_ok=True)
    assert len(agg) == len(res) == 1000
    return {
        "analytics_rows": rows,
        "parquet_size_mb": round(pq_mb, 2),
        "gen_sec": round(t_gen, 3),
        "parquet_write_sec": round(t_pq_write, 3),
        "polars_scan_agg_sec": round(t_polars, 3),
        "duckdb_scan_agg_sec": round(t_duckdb, 3),
    }


def bench_nvme_io(size_mb: int = 512) -> dict:
    f = SCRATCH / "io_bench.bin"
    chunk = os.urandom(4 * 1024 * 1024)  # 4 MiB incompressible
    n_chunks = size_mb // 4

    t0 = time.perf_counter()
    with f.open("wb") as fp:
        for _ in range(n_chunks):
            fp.write(chunk)
        fp.flush()
        os.fsync(fp.fileno())
    t_write = time.perf_counter() - t0

    t1 = time.perf_counter()
    total = 0
    with f.open("rb") as fp:
        while data := fp.read(4 * 1024 * 1024):
            total += len(data)
    t_read = time.perf_counter() - t1

    f.unlink(missing_ok=True)
    return {
        "nvme_io_mb": size_mb,
        "nvme_seq_write_fsync_mbs": round(size_mb / t_write, 1),
        "nvme_cached_read_mbs": round((total / (1024 * 1024)) / t_read, 1),
    }


def main() -> None:
    metrics = {}
    metrics.update(bench_dgemm())
    metrics.update(bench_analytics())
    metrics.update(bench_nvme_io())
    try:
        SCRATCH.rmdir()
    except OSError:
        pass
    print("AIOS_METRICS:" + json.dumps(metrics))


if __name__ == "__main__":
    main()
