#!/usr/bin/env python3
"""Benchmark + profiling harness for the face-recognition pipeline.

Measure-first tool for production hardening (Area 1). Loads the REAL pipeline
in-process (no HTTP), confirms the ONNX execution providers actually in use,
and measures wall-clock latency of each stage (detect / align / embed / full),
embedding batch-size scaling, and pgvector 1:N search latency vs hnsw.ef_search.

Only reads models + DB; never mutates. Each section is independently guarded so
a single failure (bad image, DB down) never aborts the whole run.

Usage:
    ./venv/bin/python scripts/benchmark.py --iters 100 --json
"""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

# Make the project root importable when run as `./venv/bin/python scripts/benchmark.py`.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.core.config import get_settings  # noqa: E402
from app.recognition.pipeline import RecognitionPipeline  # noqa: E402


# --------------------------------------------------------------------------- #
# Timing helpers
# --------------------------------------------------------------------------- #
def _percentiles(samples_ms: list[float]) -> dict[str, float]:
    """Return p50/p95/p99/mean/min/max (ms) + throughput (ops/s) for a sample list."""
    if not samples_ms:
        return {}
    s = sorted(samples_ms)
    n = len(s)

    def pct(p: float) -> float:
        # nearest-rank percentile
        k = max(0, min(n - 1, int(round(p / 100.0 * (n - 1)))))
        return s[k]

    mean = statistics.fmean(s)
    return {
        "n": n,
        "p50_ms": round(pct(50), 3),
        "p95_ms": round(pct(95), 3),
        "p99_ms": round(pct(99), 3),
        "mean_ms": round(mean, 3),
        "min_ms": round(s[0], 3),
        "max_ms": round(s[-1], 3),
        "throughput_per_s": round(1000.0 / mean, 1) if mean > 0 else None,
    }


def _time_calls(fn, iters: int) -> list[float]:
    """Run `fn` `iters` times, returning per-call latency in milliseconds."""
    out: list[float] = []
    for _ in range(iters):
        t0 = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t0) * 1000.0)
    return out


def _fmt_row(name: str, stats: dict) -> str:
    if not stats:
        return f"  {name:<28} (no data)"
    return (
        f"  {name:<28} p50={stats['p50_ms']:>8.3f}  p95={stats['p95_ms']:>8.3f}  "
        f"p99={stats['p99_ms']:>8.3f}  mean={stats['mean_ms']:>8.3f}  "
        f"thr={stats['throughput_per_s']:>8.1f}/s"
    )


# --------------------------------------------------------------------------- #
# Input gathering
# --------------------------------------------------------------------------- #
def gather_sample_images(pipeline: RecognitionPipeline, limit: int = 12) -> list[tuple[str, np.ndarray]]:
    """Find full images under ./faces that yield exactly-detectable faces.

    Returns a list of (name, bgr_image). Images where detection fails are skipped.
    """
    faces_dir = ROOT / "faces"
    candidates: list[Path] = []
    if faces_dir.exists():
        for ext in ("*.jpg", "*.jpeg", "*.png"):
            candidates.extend(sorted(faces_dir.rglob(ext)))
    usable: list[tuple[str, np.ndarray]] = []
    for p in candidates:
        if len(usable) >= limit:
            break
        try:
            img = pipeline.decode_image(p.read_bytes())
        except Exception:
            continue
        try:
            faces = pipeline.detector.detect(img, max_num=1)
        except Exception:
            continue
        if faces and min(faces[0].width, faces[0].height) >= pipeline.min_face_size:
            usable.append((p.name, img))
    return usable


# --------------------------------------------------------------------------- #
# Benchmark sections
# --------------------------------------------------------------------------- #
def bench_stages(pipeline: RecognitionPipeline, images: list[tuple[str, np.ndarray]], iters: int) -> dict:
    """Measure detection / alignment / embedding / full-pipeline latency.

    Cycles through the usable images so we are not over-fitting one photo. For
    each iteration a (image, precomputed face, aligned crop) triple is reused so
    each stage times only its own work.
    """
    # Precompute detection results + aligned crops for the alignment/embed stages.
    prepared = []
    for name, img in images:
        faces = pipeline.detector.detect(img, max_num=1)
        if not faces:
            continue
        face = faces[0]
        aligned = pipeline.aligner.align(img, face.landmarks)
        prepared.append((img, face, aligned))
    if not prepared:
        return {}

    nimg = len(prepared)
    # rotating counter so each stage walks through all prepared inputs
    state = {"i": 0}

    def nxt():
        item = prepared[state["i"] % nimg]
        state["i"] += 1
        return item

    def do_detect():
        img, _, _ = nxt()
        pipeline.detector.detect(img, max_num=1)

    def do_align():
        _, face, _ = prepared[state["i"] % nimg]
        state["i"] += 1
        img = prepared[(state["i"] - 1) % nimg][0]
        pipeline.aligner.align(img, face.landmarks)

    def do_embed():
        _, _, aligned = nxt()
        pipeline.embedder.embed(aligned)

    def do_full():
        img, _, _ = nxt()
        pipeline._process_largest(img)

    # warmup each path (GPU kernel JIT already done globally, but keep caches warm)
    for _ in range(10):
        do_detect(); do_align(); do_embed(); do_full()

    state["i"] = 0
    det = _time_calls(do_detect, iters)
    state["i"] = 0
    ali = _time_calls(do_align, iters)
    state["i"] = 0
    emb = _time_calls(do_embed, iters)
    state["i"] = 0
    full = _time_calls(do_full, iters)

    return {
        "images_used": nimg,
        "detection": _percentiles(det),
        "alignment": _percentiles(ali),
        "embedding": _percentiles(emb),
        "full_pipeline": _percentiles(full),
    }


def bench_embed_batch(
    pipeline: RecognitionPipeline,
    images: list[tuple[str, np.ndarray]],
    iters: int,
    batch_sizes=(1, 2, 4, 8, 16, 32),
) -> dict:
    """Embedding throughput vs batch size through the real ONNX session.

    Uses the embedder's own `_preprocess` + raw `session.run`, so this exercises
    *true* batched inference (one GPU call for N faces), quantifying the headroom
    a request-batcher behind the async API would unlock. Falls back to per-image
    looping and flags it if the exported model rejects N>1.
    """
    # Build a pool of aligned 112x112 crops to draw batches from.
    crops: list[np.ndarray] = []
    for _, img in images:
        faces = pipeline.detector.detect(img, max_num=1)
        if faces:
            crops.append(pipeline.aligner.align(img, faces[0].landmarks))
    if not crops:
        return {}

    emb = pipeline.embedder
    results: dict[str, dict] = {}
    true_batch_supported = True

    # Probe whether the ONNX session accepts batch > 1.
    try:
        probe = emb._preprocess([crops[0], crops[0]])
        emb.session.run([emb.output_name], {emb.input_name: probe})
    except Exception as e:  # fixed batch-1 export
        true_batch_supported = False
        probe_err = str(e)

    for bs in batch_sizes:
        # assemble a batch of bs crops (cycle the pool)
        batch = [crops[i % len(crops)] for i in range(bs)]
        if true_batch_supported:
            blob = emb._preprocess(batch)

            def run_batch(blob=blob):
                emb.session.run([emb.output_name], {emb.input_name: blob})

            # warmup
            for _ in range(5):
                run_batch()
            samples = _time_calls(run_batch, iters)
            mode = "true_onnx_batch"
        else:
            def run_loop(batch=batch):
                for c in batch:
                    emb.embed(c)

            for _ in range(5):
                run_loop()
            samples = _time_calls(run_loop, iters)
            mode = "python_loop_fallback"

        st = _percentiles(samples)
        # throughput in FACES/s (bs faces per timed call)
        faces_per_s = round(bs * 1000.0 / st["mean_ms"], 1) if st.get("mean_ms") else None
        results[str(bs)] = {
            "mode": mode,
            "batch_latency_ms_p50": st.get("p50_ms"),
            "batch_latency_ms_mean": st.get("mean_ms"),
            "per_face_ms_mean": round(st["mean_ms"] / bs, 3) if st.get("mean_ms") else None,
            "faces_per_s": faces_per_s,
        }

    return {
        "true_batch_supported": true_batch_supported,
        "probe_error": None if true_batch_supported else probe_err,
        "input_shape": emb.session.get_inputs()[0].shape,
        "by_batch_size": results,
    }


def bench_pgvector(
    query_vec: np.ndarray,
    ef_values=(40, 80, 160, 320),
    queries: int = 50,
) -> dict:
    """pgvector 1:N cosine search latency vs hnsw.ef_search.

    Uses asyncpg synchronously via a tiny event loop. Formats the probe vector
    as a '[...]'::vector literal. Skips cleanly if the DB is unreachable.
    """
    import asyncio

    try:
        import asyncpg  # noqa: F401
    except Exception as e:
        return {"skipped": True, "reason": f"asyncpg import failed: {e}"}

    vec_literal = "[" + ",".join(f"{x:.7f}" for x in query_vec.tolist()) + "]"

    async def run() -> dict:
        import asyncpg
        try:
            conn = await asyncpg.connect(
                host="localhost", port=5432, user="postgres",
                password="1234", database="facedb", timeout=5,
            )
        except Exception as e:
            return {"skipped": True, "reason": f"connect failed: {e}"}

        try:
            total = await conn.fetchval("SELECT count(*) FROM faces WHERE is_active")
            out: dict[str, dict] = {}
            sql = (
                "SELECT id, 1 - (embedding <=> $1::vector) AS sim "
                "FROM faces WHERE is_active "
                "ORDER BY embedding <=> $1::vector LIMIT 10"
            )
            for ef in ef_values:
                samples: list[float] = []
                topk_sim = None
                # warmup
                async with conn.transaction():
                    await conn.execute(f"SET LOCAL hnsw.ef_search = {ef}")
                    await conn.fetch(sql, vec_literal)
                for _ in range(queries):
                    t0 = time.perf_counter()
                    async with conn.transaction():
                        await conn.execute(f"SET LOCAL hnsw.ef_search = {ef}")
                        rows = await conn.fetch(sql, vec_literal)
                    samples.append((time.perf_counter() - t0) * 1000.0)
                    if topk_sim is None and rows:
                        topk_sim = round(float(rows[0]["sim"]), 4)
                st = _percentiles(samples)
                st["top1_sim"] = topk_sim
                out[str(ef)] = st
            return {"gallery_active_rows": total, "by_ef_search": out}
        finally:
            await conn.close()

    try:
        return asyncio.run(run())
    except Exception as e:
        return {"skipped": True, "reason": f"search benchmark error: {e}"}


# --------------------------------------------------------------------------- #
# GPU / provider context
# --------------------------------------------------------------------------- #
def gpu_note() -> str:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,driver_version",
             "--format=csv,noheader"],
            capture_output=True, text=True, timeout=10,
        )
        return out.stdout.strip() or "(nvidia-smi returned no output)"
    except Exception as e:
        return f"(nvidia-smi unavailable: {e})"


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description="Face-recognition pipeline benchmark harness")
    ap.add_argument("--iters", type=int, default=100, help="measured iterations per stage (default 100)")
    ap.add_argument("--warmup", type=int, default=10, help="warmup iterations (excluded from stats)")
    ap.add_argument("--max-images", type=int, default=12, help="max sample images to use")
    ap.add_argument("--search-queries", type=int, default=50, help="pgvector queries per ef_search")
    ap.add_argument("--json", action="store_true", help="also dump raw results to scripts/benchmark_results.json")
    args = ap.parse_args()

    results: dict = {"meta": {}}

    print("=" * 78)
    print("FACE RECOGNITION PIPELINE BENCHMARK")
    print("=" * 78)

    g = gpu_note()
    print(f"\nGPU (nvidia-smi): {g}")
    results["meta"]["gpu"] = g

    import onnxruntime as ort
    print(f"onnxruntime-gpu version: {ort.__version__}")
    results["meta"]["onnxruntime_version"] = ort.__version__

    # ---- load pipeline in-process ----
    print("\nLoading pipeline (RecognitionPipeline.from_settings)...")
    t0 = time.perf_counter()
    settings = get_settings()
    pipeline = RecognitionPipeline.from_settings(settings)
    load_s = time.perf_counter() - t0
    print(f"  loaded in {load_s:.2f}s")

    det_providers = pipeline.detector.session.get_providers()
    emb_providers = pipeline.embedder.session.get_providers()
    print(f"  detector providers (active): {det_providers}")
    print(f"  embedder providers (active): {emb_providers}")
    results["meta"].update({
        "requested_providers": settings.onnx_providers_list,
        "detector_providers_active": det_providers,
        "embedder_providers_active": emb_providers,
        "detector_input_size": settings.DETECTION_INPUT_SIZE,
        "arcface_input_shape": pipeline.embedder.session.get_inputs()[0].shape,
        "pipeline_load_seconds": round(load_s, 2),
        "iters": args.iters,
    })

    # ---- global warmup (first GPU call JIT-compiles kernels on Blackwell) ----
    print(f"\nGlobal warmup ({args.warmup} iters, excluded from stats)...")
    pipeline.warmup()
    dummy = np.zeros((640, 640, 3), np.uint8)
    for _ in range(args.warmup):
        try:
            pipeline.detector.detect(dummy, max_num=1)
            pipeline.embedder.embed(np.zeros((112, 112, 3), np.uint8))
        except Exception:
            break

    # ---- gather sample images ----
    print("\nGathering usable sample images from ./faces ...")
    images = gather_sample_images(pipeline, limit=args.max_images)
    print(f"  {len(images)} usable images with detectable faces: "
          f"{[n for n, _ in images][:6]}{' ...' if len(images) > 6 else ''}")
    results["meta"]["sample_images"] = [n for n, _ in images]

    # ---- stage latency ----
    print("\n" + "-" * 78)
    print(f"STAGE LATENCY (ms)  —  {args.iters} iters each")
    print("-" * 78)
    if images:
        stages = bench_stages(pipeline, images, args.iters)
        results["stages"] = stages
        for key in ("detection", "alignment", "embedding", "full_pipeline"):
            print(_fmt_row(key, stages.get(key, {})))
        # Python orchestration overhead = full - (detect + align + embed)
        try:
            s = stages
            overhead = (s["full_pipeline"]["mean_ms"]
                        - s["detection"]["mean_ms"]
                        - s["alignment"]["mean_ms"]
                        - s["embedding"]["mean_ms"])
            results["stages"]["python_overhead_ms_mean"] = round(overhead, 3)
            print(f"\n  Python orchestration overhead (full - sum of stages): "
                  f"{overhead:.3f} ms/call")
        except Exception:
            pass
    else:
        print("  SKIPPED: no usable images found.")
        results["stages"] = {"skipped": True, "reason": "no usable images"}

    # ---- embedding batch curve ----
    print("\n" + "-" * 78)
    print("EMBEDDING BATCH SCALING (raw ONNX session)")
    print("-" * 78)
    if images:
        batch = bench_embed_batch(pipeline, images, args.iters)
        results["embed_batch"] = batch
        if batch:
            print(f"  true ONNX batching supported: {batch['true_batch_supported']}  "
                  f"(input shape {batch['input_shape']})")
            if not batch["true_batch_supported"]:
                print(f"    note: {batch['probe_error']}")
            print(f"  {'batch':>6} {'mode':>20} {'lat_p50_ms':>12} {'per_face_ms':>12} {'faces/s':>10}")
            for bs, d in batch["by_batch_size"].items():
                print(f"  {bs:>6} {d['mode']:>20} {d['batch_latency_ms_p50']:>12} "
                      f"{d['per_face_ms_mean']:>12} {d['faces_per_s']:>10}")
    else:
        print("  SKIPPED: no usable images found.")
        results["embed_batch"] = {"skipped": True}

    # ---- pgvector search ----
    print("\n" + "-" * 78)
    print("PGVECTOR 1:N SEARCH LATENCY vs hnsw.ef_search")
    print("-" * 78)
    # obtain a real probe embedding
    probe_vec = None
    if images:
        try:
            probe_vec = pipeline._process_largest(images[0][1]).embedding
        except Exception:
            probe_vec = None
    if probe_vec is None:
        # fallback: pull one embedding from the DB
        try:
            out = subprocess.run(
                ["psql", "-h", "localhost", "-U", "postgres", "-d", "facedb",
                 "-tAc", "SELECT embedding FROM faces WHERE is_active LIMIT 1"],
                capture_output=True, text=True, timeout=10,
                env={"PGPASSWORD": "1234", "PATH": "/usr/bin:/bin"},
            )
            raw = out.stdout.strip().strip("[]")
            probe_vec = np.array([float(x) for x in raw.split(",")], dtype=np.float32)
        except Exception:
            probe_vec = None

    if probe_vec is not None:
        search = bench_pgvector(probe_vec, queries=args.search_queries)
        results["pgvector_search"] = search
        if search.get("skipped"):
            print(f"  SKIPPED: {search['reason']}")
        else:
            print(f"  gallery active rows: {search['gallery_active_rows']}")
            print(f"  {'ef_search':>10} {'p50_ms':>10} {'p95_ms':>10} {'p99_ms':>10} {'top1_sim':>10}")
            for ef, st in search["by_ef_search"].items():
                print(f"  {ef:>10} {st['p50_ms']:>10} {st['p95_ms']:>10} "
                      f"{st['p99_ms']:>10} {st.get('top1_sim'):>10}")
    else:
        print("  SKIPPED: could not obtain a probe embedding.")
        results["pgvector_search"] = {"skipped": True, "reason": "no probe embedding"}

    print("\n" + "=" * 78)
    print("DONE")
    print("=" * 78)

    if args.json:
        out_path = ROOT / "scripts" / "benchmark_results.json"
        out_path.write_text(json.dumps(results, indent=2, default=str))
        print(f"\nRaw results written to {out_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
