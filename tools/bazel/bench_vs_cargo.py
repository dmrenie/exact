#!/usr/bin/env python3
"""Apples-to-apples benchmark of Cargo vs Bazel on Exact's Rust builds and tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GATE_PKGS = [
    "exact-num",
    "exact-color",
    "exact-motion",
    "exact-plan",
    "contract-syntax",
    "contract-types",
    "contract-checking",
]


def timed(argv: list[str], *, env: dict[str, str] | None = None, cwd: Path = ROOT) -> float:
    t0 = time.perf_counter()
    res = subprocess.run(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    dt = time.perf_counter() - t0
    if res.returncode != 0:
        print(f"FAILED ({res.returncode}): {' '.join(argv)}\n{res.stdout[-3000:]}")
        raise SystemExit(res.returncode)
    return dt


def run_cargo_gate(target_dir: Path, *, combined: bool = False) -> float:
    env = dict(os.environ, CARGO_TARGET_DIR=str(target_dir), CARGO_INCREMENTAL="1")
    t0 = time.perf_counter()
    timed(["cargo", "check", "--offline", "--keep-going"], env=env)
    if combined:
        args = ["cargo", "test", "--offline", "--lib", "--no-fail-fast"]
        for p in GATE_PKGS:
            args.extend(["-p", p])
        timed(args, env=env)
    else:
        for p in GATE_PKGS:
            timed(["cargo", "test", "--offline", "--lib", "--no-fail-fast", "-p", p], env=env)
    return time.perf_counter() - t0


def run_cargo_gate_tests_only(target_dir: Path, *, combined: bool = False) -> float:
    env = dict(os.environ, CARGO_TARGET_DIR=str(target_dir), CARGO_INCREMENTAL="1")
    t0 = time.perf_counter()
    if combined:
        args = ["cargo", "test", "--offline", "--lib", "--no-fail-fast"]
        for p in GATE_PKGS:
            args.extend(["-p", p])
        timed(args, env=env)
    else:
        for p in GATE_PKGS:
            timed(["cargo", "test", "--offline", "--lib", "--no-fail-fast", "-p", p], env=env)
    return time.perf_counter() - t0


def run_bazel(output_base: Path, targets: list[str], *, disk_cache: Path | None = None, extra: list[str] = ()) -> float:
    cmd = ["bazel", f"--output_base={output_base}", "test", f"--disk_cache={disk_cache or ''}", *extra, *targets]
    return timed(cmd)


def warm_bazel_server(output_base: Path) -> None:
    """Start Bazel server and fetch repositories (equivalent to `cargo fetch`) before timing."""
    timed(["bazel", f"--output_base={output_base}", "fetch", "//:default_libs", "//:gate_unit_tests"])


def shutdown_bazel(output_base: Path) -> None:
    subprocess.run(["bazel", f"--output_base={output_base}", "shutdown"], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def write_touch(path: Path, original: str, token: str) -> None:
    marker = f"\n#[allow(dead_code)]\nconst _BENCH_TOUCH: u32 = {token};\n"
    path.write_text(original + marker)


def main() -> None:
    results: dict[str, dict[str, float]] = {}
    with tempfile.TemporaryDirectory(prefix="exact-bench-") as tmp_str:
        tmp = Path(tmp_str)
        cargo_gate_only_dir = tmp / "cargo-gate-only"
        cargo_full_dir = tmp / "cargo-full"
        bazel_gate_only_base = tmp / "bazel-gate-only"
        bazel_full_base = tmp / "bazel-full"
        bazel_cache_base = tmp / "bazel-cache-restore"
        bazel_disk_cache = tmp / "bazel-disk-cache"
        bazel_disk_cache.mkdir()

        try:
            # --- 1. Cold build + test: 7 gate unit test suites alone ---
            print("1/6 Cold 7 gate unit test suites (Cargo vs Bazel)...", flush=True)
            warm_bazel_server(bazel_gate_only_base)
            c_cold_7_seq = run_cargo_gate_tests_only(cargo_gate_only_dir, combined=False)
            shutil.rmtree(cargo_gate_only_dir)
            c_cold_7_comb = run_cargo_gate_tests_only(cargo_gate_only_dir, combined=True)
            b_cold_7 = run_bazel(bazel_gate_only_base, ["//:gate_unit_tests"])
            results["cold_7_gate_tests"] = {
                "cargo_gate_sequential_s": round(c_cold_7_seq, 2),
                "cargo_combined_s": round(c_cold_7_comb, 2),
                "bazel_s": round(b_cold_7, 2),
            }
            print("  ->", results["cold_7_gate_tests"], flush=True)
            shutdown_bazel(bazel_gate_only_base)

            # --- 2. Cold build + test: Full Blocking Gate Rust suite (57 default-members + 7 unit tests) ---
            print("2/6 Cold full gate (57 default-members + 7 unit tests)...", flush=True)
            warm_bazel_server(bazel_full_base)
            c_cold_full = run_cargo_gate(cargo_full_dir, combined=False)
            b_cold_full = run_bazel(bazel_full_base, ["//:default_libs", "//:gate_unit_tests"], disk_cache=bazel_disk_cache)
            results["cold_full_gate"] = {
                "cargo_gate_sequential_s": round(c_cold_full, 2),
                "bazel_full_rlibs_s": round(b_cold_full, 2),
            }
            print("  ->", results["cold_full_gate"], flush=True)

            # --- 3. Warm no-op re-run: Full Blocking Gate Rust suite ---
            print("3/6 Warm no-op full gate...", flush=True)
            c_noop_seq = run_cargo_gate(cargo_full_dir, combined=False)
            c_noop_comb = run_cargo_gate(cargo_full_dir, combined=True)
            b_noop = run_bazel(bazel_full_base, ["//:default_libs", "//:gate_unit_tests"], disk_cache=bazel_disk_cache)
            results["warm_noop_full_gate"] = {
                "cargo_gate_sequential_s": round(c_noop_seq, 2),
                "cargo_combined_s": round(c_noop_comb, 2),
                "bazel_s": round(b_noop, 2),
            }
            print("  ->", results["warm_noop_full_gate"], flush=True)

            # --- 4. Incremental leaf crate edit: contract/checking/src/lib.rs ---
            print("4/6 Incremental leaf crate edit (contract/checking/src/lib.rs)...", flush=True)
            leaf_file = ROOT / "contract/checking/src/lib.rs"
            leaf_orig = leaf_file.read_text()
            try:
                write_touch(leaf_file, leaf_orig, "101")
                c_leaf_seq = run_cargo_gate(cargo_full_dir, combined=False)
                write_touch(leaf_file, leaf_orig, "102")
                c_leaf_comb = run_cargo_gate(cargo_full_dir, combined=True)
                write_touch(leaf_file, leaf_orig, "103")
                b_leaf = run_bazel(bazel_full_base, ["//:default_libs", "//:gate_unit_tests"], disk_cache=bazel_disk_cache)
            finally:
                leaf_file.write_text(leaf_orig)
            results["incremental_leaf_edit_contract_checking"] = {
                "cargo_gate_sequential_s": round(c_leaf_seq, 2),
                "cargo_combined_s": round(c_leaf_comb, 2),
                "bazel_s": round(b_leaf, 2),
            }
            print("  ->", results["incremental_leaf_edit_contract_checking"], flush=True)

            # --- 5. Incremental mid-graph edit: plan/src/lib.rs ---
            print("5/6 Incremental mid-graph edit (plan/src/lib.rs)...", flush=True)
            mid_file = ROOT / "plan/src/lib.rs"
            mid_orig = mid_file.read_text()
            try:
                # Re-sync warm state after restoring leaf_file
                run_cargo_gate(cargo_full_dir, combined=True)
                run_bazel(bazel_full_base, ["//:default_libs", "//:gate_unit_tests"], disk_cache=bazel_disk_cache)

                write_touch(mid_file, mid_orig, "201")
                c_mid_seq = run_cargo_gate(cargo_full_dir, combined=False)
                write_touch(mid_file, mid_orig, "202")
                c_mid_comb = run_cargo_gate(cargo_full_dir, combined=True)
                write_touch(mid_file, mid_orig, "203")
                b_mid = run_bazel(bazel_full_base, ["//:default_libs", "//:gate_unit_tests"], disk_cache=bazel_disk_cache)
            finally:
                mid_file.write_text(mid_orig)
            results["incremental_mid_edit_plan"] = {
                "cargo_gate_sequential_s": round(c_mid_seq, 2),
                "cargo_combined_s": round(c_mid_comb, 2),
                "bazel_s": round(b_mid, 2),
            }
            print("  ->", results["incremental_mid_edit_plan"], flush=True)

            # --- 6. Fresh worktree / clean output_base with warm Bazel disk cache ---
            print("6/6 Clean checkout with shared Bazel disk cache...", flush=True)
            warm_bazel_server(bazel_cache_base)
            b_cached_fresh = run_bazel(bazel_cache_base, ["//:default_libs", "//:gate_unit_tests"], disk_cache=bazel_disk_cache)
            results["fresh_worktree_with_shared_cache"] = {
                "cargo_clean_s": round(c_cold_full, 2),
                "bazel_cached_s": round(b_cached_fresh, 2),
            }
            print("  ->", results["fresh_worktree_with_shared_cache"], flush=True)

            print("\n=== SUMMARY JSON ===")
            print(json.dumps(results, indent=2))
        finally:
            shutdown_bazel(bazel_gate_only_base)
            shutdown_bazel(bazel_full_base)
            shutdown_bazel(bazel_cache_base)


if __name__ == "__main__":
    main()
