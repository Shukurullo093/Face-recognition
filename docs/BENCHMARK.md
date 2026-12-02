# Face Recognition Pipeline — Benchmark & Optimization Report

**Area 1 of production hardening: "measure first, then optimize."**
Reproduce with:

```bash
cd /home/agent/Desktop/hf/FR
./venv/bin/python scripts/benchmark.py --iters 100 --json
```

Harness: [`scripts/benchmark.py`](../scripts/benchmark.py). Raw numbers:
[`scripts/benchmark_results.json`](../scripts/benchmark_results.json). The harness loads the
**real** `RecognitionPipeline` in-process (no HTTP), warms up the GPU (first call JIT-compiles
kernels on Blackwell), and measures wall-clock latency with `time.perf_counter`. No `app/` code,
models, or migrations were modified.

---

## 1. Hardware / software context

| Item | Value |
|---|---|
| GPU | NVIDIA GeForce RTX 5070 (Blackwell, sm_120), 12227 MiB, driver 590.48.01 |
| onnxruntime-gpu | 1.26.0 |
| Providers requested | `CUDAExecutionProvider, CPUExecutionProvider` |
| Providers **active** (detector) | `['CUDAExecutionProvider', 'CPUExecutionProvider']` ✅ CUDA in use |
| Providers **active** (embedder) | `['CUDAExecutionProvider', 'CPUExecutionProvider']` ✅ CUDA in use |
| Detector | `scrfd_2.5g_bnkps.onnx` (3.3 MB), 640×640 input, 9 outputs (with keypoints) |
| Embedder | `arcface_r100.onnx` (174 MB), input shape `[None, 3, 112, 112]` (dynamic batch) |
| Gallery size | `SELECT count(*) FROM faces` = **2607** rows, all `is_active`, HNSW index `vector_cosine_ops (m=16, ef_construction=200)` |
| Inputs | 12 real full images from `./faces/` with detectable faces |

CUDA is confirmed active on **both** sessions (not a silent CPU fallback) — `ort.preload_dlls()` in
`RecognitionPipeline.from_settings` is doing its job.

---

## 2. Measured results (100 iterations each, warmup excluded)

### 2.1 Per-stage latency (single image, single stream)

| Stage | p50 (ms) | p95 (ms) | p99 (ms) | mean (ms) | throughput |
|---|---|---|---|---|---|
| Detection (SCRFD 640²) | 5.425 | 5.732 | 6.015 | 5.418 | 184.6 img/s |
| Alignment (similarity warp, CPU) | 0.129 | 0.229 | 0.266 | 0.140 | 7149.6 img/s |
| Embedding (ArcFace r100) | 5.135 | 5.235 | 5.259 | 5.113 | 195.6 img/s |
| **Full detect→align→embed** | **10.312** | **11.878** | **13.920** | **10.403** | **96.1 img/s** |

**Python orchestration overhead** (full mean − Σ stage means) = **−0.268 ms/call** — i.e. **within
measurement noise, effectively zero**. The Python layer adds no measurable cost on top of the GPU
kernels; it only hands blobs to ONNX Runtime.

### 2.2 Embedding batch scaling (true ONNX batched inference, raw session)

The ArcFace export has a **dynamic batch axis** (`[None, 3, 112, 112]`), so true single-call
batching works.

| Batch | Batch latency p50 (ms) | Per-face mean (ms) | Faces/s |
|---|---|---|---|
| 1 | 5.268 | 5.277 | 189.5 |
| 2 | 5.526 | 2.781 | 359.5 |
| 4 | 8.197 | 2.032 | 492.2 |
| 8 | 11.778 | 1.470 | 680.2 |
| 16 | 16.616 | 1.032 | 969.1 |
| 32 | 33.157 | 1.034 | 966.8 |

Batching the embedder is a **~5.1× throughput win** (189 → 969 faces/s). Per-face cost drops from
5.28 ms → 1.03 ms. Returns saturate at batch 16–32 (the r100 GEMMs become compute-bound), so
**batch 16 is the sweet spot**; batch 32 adds latency for no extra throughput.

### 2.3 pgvector 1:N cosine search vs `hnsw.ef_search` (2607 active rows, 50 queries each)

Query: `SELECT id, 1-(embedding <=> $1) AS sim FROM faces WHERE is_active ORDER BY embedding <=> $1 LIMIT 10`

| ef_search | p50 (ms) | p95 (ms) | p99 (ms) |
|---|---|---|---|
| 40 | 0.465 | 0.644 | 0.682 |
| 80 *(current default)* | 0.528 | 0.711 | 0.768 |
| 160 | 0.662 | 0.939 | 0.979 |
| 320 | 1.215 | 1.486 | 1.619 |

At the current gallery (2607 rows), search is **sub-millisecond** — ~140× under the README's
`<100 ms @ 100k` target. The probe used a real enrolled embedding, so top-1 similarity = 1.0
(exact self-match), confirming the index returns correct results. **Caveat:** this does not prove
behaviour at 100k+; see recommendation 4(d).

---

## 3. Where the time actually goes

For one end-to-end recognition (~10.3 ms p50), the GPU inference stages dominate and split almost
evenly:

- **Detection ≈ 5.4 ms (≈52%)** and **Embedding ≈ 5.1 ms (≈49%)** — together ~100% of the budget.
- **Alignment ≈ 0.13 ms (≈1.3%)** — negligible (CPU similarity transform).
- **pgvector search ≈ 0.5 ms (<5%)** — negligible at current scale.
- **Python orchestration ≈ 0 ms** — not measurable above noise.

**The bottleneck is GPU model inference, split roughly 50/50 between SCRFD detection and ArcFace
embedding.** Search and glue code are not the problem today. Single-stream throughput is ~96 img/s;
concurrency and batching are where headroom lives.

---

## 4. Prioritized optimization recommendations

Ranked by expected impact / effort, grounded in the numbers above.

### (a) TensorRT execution provider / TensorRT engine + FP16 — **highest impact**
Both stages are GPU-bound (§3). Moving from `CUDAExecutionProvider` to `TensorrtExecutionProvider`
(or pre-building `.trt` engines) with **FP16** typically yields **1.5–3× lower latency** on
convolutional face models, because TRT fuses kernels and halves memory bandwidth. Expected:
full pipeline **~10.3 ms → ~4–6 ms p50**, throughput ~96 → ~180–250 img/s single-stream.
- **Tradeoff:** FP16 is near-lossless for ArcFace cosine similarity (sub-0.1% recall drift in
  practice) but **must be verified** against a labeled set (§5) before production. INT8 adds another
  ~1.5–2× but needs calibration data and risks measurable TAR@FAR loss — gate it on the accuracy
  harness. First-inference engine build is slow (~minutes); cache the serialized engine and warm up
  at startup, exactly as `warmup()` already does for CUDA JIT.
- **Cost:** engine build per model/input-shape; pin TRT + ORT versions.

### (b) Request-level dynamic batching of the embedder — **high impact, API-level**
The batch curve (§2.2) shows **~5.1× embedder throughput** at batch 16 (189 → 969 faces/s) with
per-face latency 5.28 → 1.03 ms. Today each request embeds one face via `embed()` → one GPU call.
Add a **dynamic batcher** behind the async API: a short time-window/size-triggered queue
(e.g. ≤5 ms wait or 16 faces) that coalesces concurrent `/verify`, `/search`, and bulk-enroll faces
into one `embed_batch()` call. Under load this multiplies embedder throughput ~5× for a few ms of
added tail latency. The code already supports it — `ArcFaceEmbedder.embed_batch()` and
`_process_all()` batch correctly; only the API-layer queue is missing. Bulk import (`IMPORT_BATCH_SIZE=32`)
should feed batches of **16**, not 32 (§2.2 saturation).

### (c) CUDA Graphs / IO binding — **medium impact**
Each inference round-trips host→device (blob upload) and device→host (result copy). With fixed input
shapes, enabling ORT **IO binding** (pre-allocated device buffers) and **CUDA Graph capture**
removes per-call launch overhead and redundant copies — typically **5–15%** off GPU-bound latency,
and it compounds with batching. Lower priority than (a)/(b) and interacts with TRT (validate
together), but cheap to trial via ORT session options.

### (d) pgvector tuning — **low urgency now, essential at scale**
At 2607 rows everything is sub-ms (§2.3), so **keep `HNSW_EF_SEARCH=80`** (p95 0.71 ms, good
recall/latency balance; 320 triples latency for no benefit here). Before scaling to 100k–1M:
- Re-run this harness at target scale — HNSW latency grows ~log(N); the README's `<100 ms @ 100k`
  target is plausible but **must be measured**, not assumed from 2607 rows.
- Tune **`ef_search` against measured recall** (TAR@FAR) — raise only if recall is short.
- The partial index `ix_faces_embedding_hnsw_active WHERE is_active` is already the right call for
  active-only search. Current `m=16, ef_construction=200` is a sane default; raise `m` (→ 32) only
  if recall needs it at scale (costs build time + memory — note the index-build memory gotcha in
  project memory `vector-search-scale-bench.md`).
- **IVFFlat** only becomes attractive past ~10M rows (lower memory, needs `lists` tuning +
  `ANALYZE`); HNSW is the right choice until then.
- Run **`ANALYZE faces`** after large bulk imports so the planner keeps using the HNSW index.

### (e) Why a C++/Go rewrite of the inference core would buy almost nothing — **do not do it**
The measured **Python orchestration overhead is −0.27 ms/call — zero within noise** (§2.1). ONNX
Runtime already executes the detector and embedder as **native CUDA kernels**; Python only decodes
the image (OpenCV C++), builds a blob (OpenCV C++), and calls `session.run` (C++). The async API
offloads this to a worker thread via `asyncio.to_thread`, so the event loop is never blocked. Of the
~10.3 ms end-to-end, essentially **100% is GPU compute** that a C++/Go rewrite would execute
identically. Rewriting the orchestration would risk reimplementing the SCRFD decode/NMS and ArcFace
pre/post-processing for **<0.3 ms of theoretical gain**. Spend the effort on (a)–(c) — those target
the GPU kernels, which are the actual cost.

---

## 5. Accuracy — what we could and could NOT measure

**Measured:** functional correctness only. The pipeline detects, aligns, embeds, and returns
L2-normalized 512-d embeddings; a 1:N search with a real enrolled probe returns top-1 similarity
= 1.0 (exact self-match), confirming the index and cosine distance are wired correctly.

**NOT measured:** recognition **accuracy**. There is **no labeled verification/identification
dataset** in the repo (`./faces/` is a loose celebrity image set with a `Dataset.csv` of names, not
a pair/protocol benchmark with genuine/impostor labels and a threshold). We therefore **cannot**
report TAR@FAR, ROC, EER, or whether `RECOGNITION_THRESHOLD=0.35` is calibrated. **No model was
swapped** (out of scope).

**Recommended accuracy evaluation (future work):**
1. Build a **pair benchmark** in the LFW / IJB-C / AgeDB style: genuine + impostor pairs, compute
   cosine similarities, plot **ROC and report TAR@FAR** (e.g. TAR@FAR=1e-3, 1e-4).
2. **Calibrate `RECOGNITION_THRESHOLD`** from that ROC at the business's chosen FAR, rather than the
   current hard-coded 0.35.
3. Use it as the **gate for FP16/INT8** (recommendation 4a): accept a TRT engine only if TAR@FAR is
   within tolerance of the FP32 baseline.
4. **Stronger model candidates** as future accuracy levers (evaluate, don't blind-swap):
   **AdaFace ir101** trained on **glint360k / WebFace12M**, and newer **ArcFace variants**
   (e.g. partial-FC glint360k r100). These generally beat a stock ArcFace r100 on IJB-C, but any
   change must clear the pair benchmark above first.

---

*Generated by `scripts/benchmark.py`. All numbers in §1–3 are real measurements from one run on the
RTX 5070; re-running will vary by a few percent.*
