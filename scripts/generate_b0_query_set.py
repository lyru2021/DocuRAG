"""P1-1 / B-0：生成固定检索查询集（纯函数、可复现、不连数据库）。

用法（项目根目录）：
    .venv/bin/python -m scripts.generate_b0_query_set
    .venv/bin/python -m scripts.generate_b0_query_set --check

* 只读冻结题集与冻结快照，产出 ``354`` 条固定查询到
  ``evaluation/questions/b0/agent_quality_b0_queries.json``。
* ``--check`` 只校验已生成文件与重新生成结果一致（指纹 / 内容 / 快照字节），
  不写文件，供 CI / WSL 侧确认产物未被篡改。
* 绝不修改 M6-B 快照、Manifest、人审 CSV 或任何 P0-4 冻结产物。

A/B/C 三组独立；A 是锚点原文上界，不是真实用户查询召回率。
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from app.evaluation.agent_quality.b0_queries import (
    QUERY_SET_VERSION,
    build_query_set,
)

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "evaluation/questions/v2/agent_quality_v2.json"
SNAPSHOT = ROOT / "evaluation/results/agent_quality_aq-20261123-192908.json"
OUTPUT = ROOT / "evaluation/questions/b0/agent_quality_b0_queries.json"

# M6-B 快照字节口径指纹（CRLF 文件，固定 read_bytes）。
SNAPSHOT_SHA256_PREFIX = "00ed2cdb"


def build() -> dict:
    dataset = json.loads(DATASET.read_text(encoding="utf-8"))
    snapshot = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    return build_query_set(dataset, snapshot)


def _canonical_bytes(payload: dict) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, indent=2, sort_keys=True
    ).encode("utf-8") + b"\n"


def write(query_set: dict) -> Path:
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_bytes(_canonical_bytes(query_set))
    return OUTPUT


def check() -> int:
    current = build()

    snapshot_sha = hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest()
    if not snapshot_sha.startswith(SNAPSHOT_SHA256_PREFIX):
        print(f"[FAIL] snapshot bytes changed: {snapshot_sha}")
        return 1
    print(f"[OK] snapshot bytes unchanged: {snapshot_sha[:16]}...")

    if not OUTPUT.exists():
        print(f"[FAIL] query set file missing: {OUTPUT}")
        return 1

    existing = json.loads(OUTPUT.read_text(encoding="utf-8"))
    if existing.get("query_set_sha256") != current["query_set_sha256"]:
        print("[FAIL] query_set_sha256 mismatch")
        return 1
    if existing.get("queries") != current["queries"]:
        print("[FAIL] queries content drifted")
        return 1
    print(f"[OK] query_set_sha256 = {current['query_set_sha256']}")
    print(
        f"[OK] {current['n_queries']} queries / "
        f"{current['n_anchors']} anchors / "
        f"{current['n_cases_with_anchors']} cases-with-anchors / "
        f"version {current['version']}"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate / verify the B-0 fixed retrieval query set."
    )
    parser.add_argument(
        "--check", action="store_true",
        help="verify the generated file matches a fresh build (no writes)",
    )
    args = parser.parse_args()

    if args.check:
        return check()

    query_set = build()
    snapshot_sha = hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest()
    if not snapshot_sha.startswith(SNAPSHOT_SHA256_PREFIX):
        raise RuntimeError(
            f"snapshot bytes changed ({snapshot_sha}); refusing to generate"
        )

    path = write(query_set)
    print(f"version            : {query_set['version']} "
          f"(expected {QUERY_SET_VERSION})")
    print(f"n_queries          : {query_set['n_queries']}")
    print(f"n_anchors          : {query_set['n_anchors']}")
    print(f"n_cases_w_anchors  : {query_set['n_cases_with_anchors']}")
    print(f"dataset_sha256     : {query_set['dataset_sha256']}")
    print(f"query_set_sha256   : {query_set['query_set_sha256']}")
    print(f"snapshot bytes     : {snapshot_sha[:16]}... (unchanged)")
    print(f"written            : {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
