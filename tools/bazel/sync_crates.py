#!/usr/bin/env python3
"""Generate Bazel BUILD.bazel files and crates.MODULE.bazel from Exact's Cargo metadata.

Cargo.toml and Cargo.lock remain the single source of truth; this generator keeps
Exact's Bazel targets in sync with zero double maintenance and zero edits to
Exact's Cargo manifests.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Extra crates beyond workspace default-members to include in the Bazel graph.
EXTRA_CRATE_NAMES = {
    "hello-data",
    "hello-apple",
    "exact-web-js",
    "taffy",
    "ibex2",
    "ibex2-sqlite",
    "exact-shader-uniforms",
}

# Crates compiled with -Copt-level=3 even in fastbuild/dev mode, matching Cargo.toml [profile.dev].
OPT3_LOCAL_CRATES = {
    "exact-num",
    "exact-route",
    "exact-filesystem",
    "exact-forma",
    "taffy",
}

# Hot external crates compiled with -Copt-level=3 to match Cargo.toml [profile.dev.package."*"].
OPT3_EXTERNAL_CRATES = [
    "adler2",
    "crc32fast",
    "flate2",
    "fontdb",
    "kurbo",
    "memchr",
    "miniz_oxide",
    "png",
    "regex",
    "regex-automata",
    "resvg",
    "roxmltree",
    "serde",
    "serde_json",
    "sha2",
    "svgtypes",
    "tiny-skia",
    "tiny-skia-path",
    "ttf-parser",
    "usvg",
    "wasmi",
    "wasmi_core",
    "wasmi_ir",
    "zune-jpeg",
]

# Explicit feature overrides for local crates where workspace feature unification
# would otherwise turn on optional heavy backends (e.g. Hermes via ibex2/bindings).
LOCAL_FEATURE_OVERRIDES = {
    "ibex2": ["websocket"],
    "taffy": ["block_layout", "calc", "content_size", "flexbox", "grid", "parse", "std", "taffy_tree"],
}

# Exact's blocking gate unit test crates (scripts/gate.mjs).
GATE_UNIT_TEST_CRATES = [
    "exact-num",
    "exact-color",
    "exact-motion",
    "exact-plan",
    "contract-syntax",
    "contract-types",
    "contract-checking",
]

# Platform cfg(...) -> (config_setting_label, invert).
CFG_MAP = {
    'cfg(target_vendor = "apple")': ("//bazel:apple", False),
    'cfg(not(target_vendor = "apple"))': ("//bazel:apple", True),
    "cfg(windows)": ("//bazel:windows", False),
    'cfg(target_os = "android")': ("//bazel:android", False),
    'cfg(target_os = "linux")': ("//bazel:linux", False),
    'cfg(target_os = "macos")': ("//bazel:macos", False),
    "cfg(unix)": ("//bazel:unix", False),
    'cfg(target_arch = "wasm32")': ("//bazel:wasm32", False),
    'cfg(not(target_arch = "wasm32"))': ("//bazel:wasm32", True),
    'cfg(any(target_os = "macos", target_os = "linux", target_os = "windows", target_os = "android"))': (
        "//bazel:desktop_or_android",
        False,
    ),
}

# Extra static data files needed by build scripts beyond automatic source scanning.
EXTRA_BUILD_DATA = {
    "exact-kernel": [
        "kernel/build.rs",
        "kernel/tables/schema.json",
        "kernel/tables/back-history.h",
        "vendor/taffy/src/style/grid.rs",
        "docs/scale-measured.md",
    ],
    "exact-plan": [
        "plan/tables/format.json",
    ],
    "contract-lower": [
        "contract/lower/src/tags.rs",
        "kernel/tables/schema.json",
    ],
    "hello-apple": [
        "apps/hello/app.contract",
        "apps/hello/app.json",
        "Cargo.lock",
    ],
    "calendar-data": [
        "examples/calendar/app.contract",
        "examples/calendar/app.json",
        "examples/calendar/src/agenda.contract",
        "examples/calendar/src/app.contract",
        "examples/calendar/src/device.contract",
        "examples/calendar/src/editor.contract",
        "examples/calendar/src/models.contract",
        "examples/calendar/src/month.contract",
        "examples/calendar/src/stickers.contract",
        "examples/calendar/src/themes.contract",
        "examples/calendar/strings/en.json",
    ],
}

# Extra compile_data files that use concat!(env!("CARGO_MANIFEST_DIR"), ...) or dynamic include paths.
EXTRA_COMPILE_DATA = {
    "exact-bake": [
        "package.json",
        "scripts/app.schema.json",
        "apps/hello/app.contract",
    ],
    "contract": [
        "package.json",
        "kernel/tables/schema.json",
        "canvas/types.d.ts",
        "vendor/ibex/crates/ibex2/src/bindings/storage.d.ts",
    ],
}

# Extra compile-time data files needed by unit tests (e.g. include_str!).
EXTRA_TEST_COMPILE_DATA = {
    "exact-motion": ["Cargo.lock"],
}

# Extra runtime data files needed by unit tests.
EXTRA_TEST_DATA = {}

# Crates whose build.rs requires additional globs inside their own directory.
BUILD_SCRIPT_GLOBS = {
    "exact-kernel": ["build/**/*.rs", "src/style/**/*.rs", "src/wire/**/*.rs"],
    "ibex2": ["src/transport/*.mm", "src/secrets/*.mm"],
    "ibex2-sqlite": ["src/apple.c"],
}


def load_metadata() -> dict:
    out = subprocess.check_output(
        ["cargo", "metadata", "--format-version", "1", "--locked"],
        cwd=ROOT,
        text=True,
    )
    return json.loads(out)


def relpath(p: str | Path) -> str:
    return Path(p).resolve().relative_to(ROOT).as_posix()


def active_features_for_local(pkg: dict) -> list[str]:
    name = pkg["name"]
    if name in LOCAL_FEATURE_OVERRIDES:
        return list(LOCAL_FEATURE_OVERRIDES[name])
    feats = pkg.get("features", {})
    if "default" not in feats:
        return []
    active = set()
    queue = ["default"]
    while queue:
        f = queue.pop()
        if f in active:
            continue
        active.add(f)
        for item in feats.get(f, []):
            if "/" not in item and not item.startswith("dep:") and item in feats:
                queue.append(item)
    return sorted(f for f in active if f != "default")


def enabled_optional_deps(pkg: dict, active_features: list[str]) -> set[str]:
    feats = pkg.get("features", {})
    enabled = set()
    queue = list(active_features)
    if "default" in feats and pkg["name"] not in LOCAL_FEATURE_OVERRIDES:
        queue.append("default")
    seen = set()
    while queue:
        f = queue.pop()
        if f in seen:
            continue
        seen.add(f)
        for item in feats.get(f, []):
            if item.startswith("dep:"):
                enabled.add(item[4:])
            elif "/" in item:
                dep_part = item.split("/", 1)[0].rstrip("?")
                if not item.split("/", 1)[0].endswith("?"):
                    enabled.add(dep_part)
            elif item in feats:
                queue.append(item)
            else:
                enabled.add(item)
    return enabled


def scan_includes(crate_dir: Path, files: list[Path]) -> set[str]:
    """Find static relative files referenced by include_str!/include_bytes!/#[path] in Rust sources."""
    found: set[str] = set()
    pat = re.compile(r'include_(?:str|bytes)!\s*\(\s*"([^"]+)"\s*\)')
    path_attr_pat = re.compile(r'#\[\s*path\s*=\s*"([^"]+)"\s*\]')
    concat_pat = re.compile(
        r'include_(?:str|bytes)!\s*\(\s*concat!\s*\(\s*env!\s*\(\s*"CARGO_MANIFEST_DIR"\s*\)\s*,\s*"([^"]+)"\s*\)\s*\)'
    )
    for rs in files:
        try:
            txt = rs.read_text(errors="ignore")
        except OSError:
            continue
        for regex in (pat, path_attr_pat):
            for m in regex.finditer(txt):
                cand = (rs.parent / m.group(1)).resolve()
                if cand.is_file() and cand.is_relative_to(ROOT):
                    found.add(cand.relative_to(ROOT).as_posix())
        for m in concat_pat.finditer(txt):
            sub = m.group(1).lstrip("/")
            cand = (crate_dir / sub).resolve()
            if cand.is_file() and cand.is_relative_to(ROOT):
                found.add(cand.relative_to(ROOT).as_posix())
    return found


def make_label(file_rel: str, package_dirs: set[str], exports_by_pkg: dict[str, set[str]]) -> str:
    """Resolve a repo-relative file path to its owning Bazel label and register its export."""
    parts = file_rel.split("/")
    for i in range(len(parts) - 1, 0, -1):
        cand_pkg = "/".join(parts[:i])
        if cand_pkg in package_dirs:
            sub = "/".join(parts[i:])
            exports_by_pkg[cand_pkg].add(sub)
            return f"//{cand_pkg}:{sub}"
    exports_by_pkg[""].add(file_rel)
    return f"//:{file_rel}"


def fmt_list(items: list[str], indent: int = 8) -> str:
    if not items:
        return "[]"
    pad = " " * indent
    inner = "".join(f'{pad}"{x}",\n' for x in items)
    return f"[\n{inner}{' ' * (indent - 4)}]"


def fmt_deps_expr(uncond: list[str], cond: dict[str, list[str]], indent: int = 4) -> str:
    parts = []
    if uncond:
        parts.append(fmt_list(sorted(set(uncond)), indent + 4))
    for cfg in sorted(cond):
        items = sorted(set(cond[cfg]))
        if not items:
            continue
        setting, invert = CFG_MAP[cfg]
        pad = " " * (indent + 4)
        items_str = fmt_list(items, indent + 12)
        if invert:
            parts.append(
                f'select({{\n{pad}"{setting}": [],\n{pad}"//conditions:default": {items_str},\n{" " * indent}}})'
            )
        else:
            parts.append(
                f'select({{\n{pad}"{setting}": {items_str},\n{pad}"//conditions:default": [],\n{" " * indent}}})'
            )
    if not parts:
        return "[]"
    return " + ".join(parts)


def main() -> None:
    meta = load_metadata()
    pkgs = {p["id"]: p for p in meta["packages"]}
    resolve = {n["id"]: n for n in meta["resolve"]["nodes"]}
    ws_defaults = set(meta["workspace_default_members"])

    # Compute closure of local crates to Bazelify.
    start_ids = [
        pid
        for pid, p in pkgs.items()
        if pid in ws_defaults or p["name"] in EXTRA_CRATE_NAMES
    ]
    selected_ids: set[str] = set()
    queue = list(start_ids)
    while queue:
        pid = queue.pop()
        if pid in selected_ids:
            continue
        p = pkgs[pid]
        if p["source"] is not None:
            continue
        if p["name"] in ("hermes-lean-sys", "exact-ureq"):
            continue
        selected_ids.add(pid)
        active = active_features_for_local(p)
        opt_enabled = enabled_optional_deps(p, active)
        dep_names_wanted = set()
        for d in p["dependencies"]:
            if d.get("optional"):
                key = d.get("rename") or d["name"]
                if key not in opt_enabled and d["name"] not in opt_enabled:
                    continue
            if d.get("kind") == "dev" and p["name"] == "ibex2":
                continue
            dep_names_wanted.add(d["name"])
        for dep_id in resolve[pid]["dependencies"]:
            dp = pkgs[dep_id]
            if dp["source"] is None and dp["name"] in dep_names_wanted:
                queue.append(dep_id)

    local_dir: dict[str, str] = {}
    local_by_name: dict[str, dict] = {}
    for pid in selected_ids:
        p = pkgs[pid]
        d = str(Path(relpath(p["manifest_path"])).parent.as_posix())
        local_dir[pid] = d
        local_by_name[p["name"]] = p

    package_dirs: set[str] = set(local_dir.values()) | {"bazel", "bazel/deps"}
    exports_by_pkg: dict[str, set[str]] = defaultdict(set)

    proc_macro_names: set[str] = set()
    for p in pkgs.values():
        for t in p["targets"]:
            if "proc-macro" in t["kind"]:
                proc_macro_names.add(p["name"])

    # Collect all direct external crates actually needed by selected_ids (normal/build/dev),
    # recording exact resolved package IDs per consumer so multi-version crates (e.g. getrandom) work.
    ext_pkg_ids: set[str] = set()
    # Map (consumer_pid, dep_name, kind, target_cfg) -> resolved dep_pid
    consumer_resolved_ext: dict[tuple[str, str, str | None, str | None], str] = {}
    for pid in selected_ids:
        pkg = pkgs[pid]
        active = active_features_for_local(pkg)
        opt_enabled = enabled_optional_deps(pkg, active)
        # Map dep_name -> list of resolved external pids for this consumer
        resolved_by_name: dict[str, list[str]] = defaultdict(list)
        for dep_entry in resolve[pid].get("deps", []):
            dpid = dep_entry["pkg"]
            if pkgs[dpid]["source"] is not None:
                resolved_by_name[pkgs[dpid]["name"]].append(dpid)
        for d in pkg["dependencies"]:
            if d.get("optional"):
                key = d.get("rename") or d["name"]
                if key not in opt_enabled and d["name"] not in opt_enabled:
                    continue
            if d.get("kind") == "dev" and pkg["name"] == "ibex2":
                continue
            if d["name"] in local_by_name or d["name"] in ("hermes-lean-sys", "exact-ureq"):
                continue
            target_cfg = d.get("target")
            if target_cfg and target_cfg not in CFG_MAP:
                continue
            cands = resolved_by_name.get(d["name"], [])
            if not cands:
                continue
            # Pick matching version if multiple
            chosen = cands[0]
            if len(cands) > 1:
                req = d.get("req", "")
                for c in cands:
                    ver = pkgs[c]["version"]
                    major_minor = ".".join(ver.split(".")[:2])
                    if req.lstrip("^~=") in (ver, major_minor, ver.split(".")[0]):
                        chosen = c
                        break
            ext_pkg_ids.add(chosen)
            consumer_resolved_ext[(pid, d["name"], d.get("kind"), target_cfg)] = chosen

    # Assign Cargo alias names in bazel/deps/Cargo.toml (only disambiguate multi-version crates).
    by_ext_name: dict[str, list[str]] = defaultdict(list)
    for epid in ext_pkg_ids:
        by_ext_name[pkgs[epid]["name"]].append(epid)
    ext_alias: dict[str, str] = {}
    for ename, epids in by_ext_name.items():
        if len(epids) == 1:
            ext_alias[epids[0]] = ename
        else:
            for epid in sorted(epids):
                v = pkgs[epid]["version"].split(".")
                ext_alias[epid] = f"{ename}_{v[0]}_{v[1]}"

    def local_dep_label(dep_pkg_name: str) -> str:
        lp = local_by_name[dep_pkg_name]
        d = local_dir[lp["id"]]
        lib_name = dep_pkg_name.replace("-", "_")
        for t in lp["targets"]:
            if any(k in t["kind"] for k in ("lib", "rlib", "proc-macro")):
                lib_name = t["name"].replace("-", "_")
                break
        return f"//{d}:{lib_name}"

    def collect_deps(pkg: dict, kind_filter: set[str | None]) -> tuple[list[str], dict[str, list[str]], list[str], dict[str, list[str]], dict[str, str]]:
        pid = pkg["id"]
        active = active_features_for_local(pkg)
        opt_enabled = enabled_optional_deps(pkg, active)
        deps, proc_deps = [], []
        cond_deps: dict[str, list[str]] = defaultdict(list)
        cond_proc: dict[str, list[str]] = defaultdict(list)
        aliases: dict[str, str] = {}

        for d in pkg["dependencies"]:
            if d.get("kind") not in kind_filter:
                continue
            if d.get("optional"):
                key = d.get("rename") or d["name"]
                if key not in opt_enabled and d["name"] not in opt_enabled:
                    continue
            if d["name"] in ("hermes-lean-sys", "exact-ureq"):
                continue
            target_cfg = d.get("target")
            if target_cfg and target_cfg not in CFG_MAP:
                continue
            is_pm = d["name"] in proc_macro_names
            if d["name"] in local_by_name:
                lbl = local_dep_label(d["name"])
                if d.get("rename"):
                    aliases[lbl] = d["rename"].replace("-", "_")
            else:
                epid = consumer_resolved_ext.get((pid, d["name"], d.get("kind"), target_cfg))
                if not epid:
                    continue
                crate_key = ext_alias[epid]
                lbl = f"@crates//:{crate_key}"
                desired_rust_name = (d.get("rename") or d["name"]).replace("-", "_")
                if crate_key != d["name"] or d.get("rename"):
                    aliases[lbl] = desired_rust_name
            if target_cfg:
                (cond_proc if is_pm else cond_deps)[target_cfg].append(lbl)
            else:
                (proc_deps if is_pm else deps).append(lbl)
        return deps, cond_deps, proc_deps, cond_proc, aliases

    # Build bazel/deps/Cargo.toml + Cargo.lock (seeded from Exact's Cargo.lock).
    deps_dir = ROOT / "bazel" / "deps"
    (deps_dir / "src").mkdir(parents=True, exist_ok=True)
    (deps_dir / "src" / "lib.rs").write_text("// Synthetic manifest for Bazel crate_universe resolution.\n")
    (deps_dir / "BUILD.bazel").write_text(
        '"""Generated third-party crate manifest for Bazel crate_universe."""\n\n'
        'exports_files(["Cargo.toml", "Cargo.lock"])\n'
    )

    dep_toml_lines = [
        "# Generated by tools/bazel/sync_crates.py from Exact's Cargo.toml + Cargo.lock.",
        "[workspace]",
        "",
        "[package]",
        'name = "exact-bazel-deps"',
        'version = "0.1.0"',
        'edition = "2021"',
        "publish = false",
        "",
        "[dependencies]",
    ]
    # Also separate target-specific deps (e.g. windows-sys) so macOS/Linux don't fail on Windows-only crates.
    ext_targets: dict[str, set[str | None]] = defaultdict(set)
    for (pid, dname, kind, tcfg), epid in consumer_resolved_ext.items():
        ext_targets[epid].add(tcfg)

    uncond_epids = []
    target_epids: dict[str, list[str]] = defaultdict(list)
    for epid in sorted(ext_pkg_ids, key=lambda e: ext_alias[e]):
        tset = ext_targets[epid]
        if None in tset or len(tset) > 1:
            uncond_epids.append(epid)
        else:
            only_cfg = next(iter(tset))
            if only_cfg in ('cfg(windows)', 'cfg(target_os = "android")'):
                target_epids[only_cfg].append(epid)
            else:
                uncond_epids.append(epid)

    def dep_toml_entry(epid: str) -> str:
        p = pkgs[epid]
        alias = ext_alias[epid]
        feats = sorted(resolve[epid]["features"])
        parts = [f'version = "={p["version"]}"', "default-features = false"]
        if alias != p["name"]:
            parts.insert(0, f'package = "{p["name"]}"')
        if feats:
            feat_str = ", ".join(f'"{f}"' for f in feats)
            parts.append(f"features = [{feat_str}]")
        return f'{alias} = {{ {", ".join(parts)} }}'

    for epid in uncond_epids:
        dep_toml_lines.append(dep_toml_entry(epid))
    for cfg in sorted(target_epids):
        dep_toml_lines.append("")
        dep_toml_lines.append(f"[target.'{cfg}'.dependencies]")
        for epid in target_epids[cfg]:
            dep_toml_lines.append(dep_toml_entry(epid))
    dep_toml_lines.append("")
    (deps_dir / "Cargo.toml").write_text("\n".join(dep_toml_lines))

    # Seed bazel/deps/Cargo.lock from Exact's Cargo.lock so every single version & checksum matches,
    # then run `cargo metadata --offline` to prune unused packages while keeping exact pinned versions.
    shutil.copyfile(ROOT / "Cargo.lock", deps_dir / "Cargo.lock")
    deps_meta = json.loads(
        subprocess.check_output(
            ["cargo", "metadata", "--format-version", "1", "--manifest-path", str(deps_dir / "Cargo.toml"), "--offline"],
            cwd=deps_dir,
            text=True,
        )
    )
    resolved_ext_names = {p["name"] for p in deps_meta["packages"] if p["source"] is not None}

    # Generate BUILD.bazel for each selected local crate.
    pkg_build_contents: dict[str, str] = {}
    gate_test_labels: list[str] = []
    default_lib_labels: list[str] = []
    default_unit_test_labels: list[str] = []

    for pid in sorted(selected_ids, key=lambda x: local_dir[x]):
        pkg = pkgs[pid]
        pkg_dir_rel = local_dir[pid]
        pkg_dir = ROOT / pkg_dir_rel
        name = pkg["name"]
        version = pkg["version"]
        active_feats = active_features_for_local(pkg)

        exports_by_pkg[pkg_dir_rel].add("Cargo.toml")

        lib_target = None
        bin_targets = []
        build_target = None
        for t in pkg["targets"]:
            kinds = set(t["kind"])
            if "custom-build" in kinds:
                build_target = t
            elif kinds & {"lib", "rlib", "staticlib", "cdylib", "proc-macro"}:
                lib_target = t
            elif "bin" in kinds:
                bin_targets.append(t)

        src_rs = list((pkg_dir / "src").rglob("*.rs")) if (pkg_dir / "src").exists() else []
        compile_data_paths = scan_includes(pkg_dir, src_rs)
        for extra in EXTRA_COMPILE_DATA.get(name, []):
            if (ROOT / extra).is_file():
                compile_data_paths.add(extra)
        compile_data_labels = []
        for fp in sorted(compile_data_paths):
            if fp.startswith(pkg_dir_rel + "/src/") and fp.endswith(".rs"):
                continue
            compile_data_labels.append(make_label(fp, package_dirs, exports_by_pkg))

        loads_rust: set[str] = set()
        loads_cargo: set[str] = set()
        rules: list[str] = []

        build_script_label = None
        if build_target is not None:
            loads_cargo.add("cargo_build_script")
            bs_name = name.replace("-", "_") + "_build_script"
            build_script_label = ":" + bs_name
            bs_deps, bs_cdeps, bs_pdeps, bs_cpdeps, bs_aliases = collect_deps(pkg, {"build"})
            bs_data_labels = []
            for extra in EXTRA_BUILD_DATA.get(name, []):
                if (ROOT / extra).is_file():
                    bs_data_labels.append(make_label(extra, package_dirs, exports_by_pkg))
            bs_globs = BUILD_SCRIPT_GLOBS.get(name, [])
            bs_src_rel = Path(build_target["src_path"]).resolve().relative_to(pkg_dir).as_posix()

            lines = [
                "cargo_build_script(",
                f'    name = "{bs_name}",',
                f'    srcs = ["{bs_src_rel}"]' + (' + glob(["build/**/*.rs"])' if name == "exact-kernel" else "") + ",",
                f'    crate_root = "{bs_src_rel}",',
                f'    edition = "{build_target["edition"]}",',
                f'    pkg_name = "{name}",',
                f'    version = "{version}",',
            ]
            if active_feats:
                lines.append(f"    crate_features = {fmt_list(active_feats, 8)},")
            if bs_deps or bs_cdeps:
                lines.append(f"    deps = {fmt_deps_expr(bs_deps, bs_cdeps, 4)},")
            if bs_pdeps or bs_cpdeps:
                lines.append(f"    proc_macro_deps = {fmt_deps_expr(bs_pdeps, bs_cpdeps, 4)},")
            if bs_aliases:
                al = ", ".join(f'"{k}": "{v}"' for k, v in sorted(bs_aliases.items()))
                lines.append(f"    aliases = {{{al}}},")
            if bs_data_labels or bs_globs:
                data_exprs = []
                if bs_data_labels:
                    data_exprs.append(fmt_list(sorted(set(bs_data_labels)), 8))
                if bs_globs:
                    g_list = ", ".join(f'"{g}"' for g in bs_globs)
                    data_exprs.append(f"glob([{g_list}], allow_empty = True)")
                lines.append(f"    data = {' + '.join(data_exprs)},")
            lines.append(")")
            rules.append("\n".join(lines))

        lib_rule_name = None
        if lib_target is not None:
            lib_rule_name = lib_target["name"].replace("-", "_")
            kinds = set(lib_target["kind"])
            if "staticlib" in kinds and "lib" not in kinds and "rlib" not in kinds:
                rule_kind = "rust_static_library"
            else:
                rule_kind = "rust_library"
            loads_rust.add(rule_kind)

            deps, cdeps, pdeps, cpdeps, aliases = collect_deps(pkg, {None})
            if build_script_label:
                deps.append(build_script_label)

            lib_src_rel = Path(lib_target["src_path"]).resolve().relative_to(pkg_dir).as_posix()
            lines = [
                f"{rule_kind}(",
                f'    name = "{lib_rule_name}",',
                '    srcs = glob(["src/**/*.rs"]),',
                f'    crate_name = "{lib_rule_name}",',
                f'    crate_root = "{lib_src_rel}",',
                f'    edition = "{lib_target["edition"]}",',
                f'    version = "{version}",',
            ]
            if active_feats:
                lines.append(f"    crate_features = {fmt_list(active_feats, 8)},")
            if name in OPT3_LOCAL_CRATES:
                lines.append('    rustc_flags = ["-Copt-level=3"],')
            if compile_data_labels:
                lines.append(f"    compile_data = {fmt_list(sorted(set(compile_data_labels)), 8)},")
            if deps or cdeps:
                lines.append(f"    deps = {fmt_deps_expr(deps, cdeps, 4)},")
            if pdeps or cpdeps:
                lines.append(f"    proc_macro_deps = {fmt_deps_expr(pdeps, cpdeps, 4)},")
            if aliases:
                al = ", ".join(f'"{k}": "{v}"' for k, v in sorted(aliases.items()))
                lines.append(f"    aliases = {{{al}}},")
            lines.append(")")
            rules.append("\n".join(lines))

            if pid in ws_defaults:
                default_lib_labels.append(f"//{pkg_dir_rel}:{lib_rule_name}")

            if rule_kind == "rust_library" and pid in ws_defaults:
                loads_rust.add("rust_test")
                test_name = lib_rule_name + "_test"
                dev_deps, dev_cdeps, dev_pdeps, dev_cpdeps, dev_aliases = collect_deps(pkg, {"dev"})
                t_lines = [
                    "rust_test(",
                    f'    name = "{test_name}",',
                    f'    crate = ":{lib_rule_name}",',
                ]
                if name in OPT3_LOCAL_CRATES:
                    t_lines.append('    rustc_flags = ["-Copt-level=3"],')
                if compile_data_labels:
                    t_lines.append(f"    compile_data = {fmt_list(sorted(set(compile_data_labels)), 8)},")
                test_data_labels = [
                    make_label(extra, package_dirs, exports_by_pkg)
                    for extra in EXTRA_TEST_DATA.get(name, [])
                    if (ROOT / extra).is_file()
                ]
                test_compile_data_labels = [
                    register_export(ROOT / rel)
                    for rel in EXTRA_TEST_COMPILE_DATA.get(name, [])
                    if (ROOT / rel).exists()
                ]
                if test_compile_data_labels:
                    t_lines.append(f"    compile_data = {fmt_list(sorted(set(test_compile_data_labels)), 8)},")
                if test_data_labels:
                    t_lines.append(f"    data = {fmt_list(sorted(set(test_data_labels)), 8)},")
                    t_lines.append(f'    rustc_env = {{"CARGO_MANIFEST_DIR": "{pkg_dir_rel}"}},')
                if dev_deps or dev_cdeps:
                    t_lines.append(f"    deps = {fmt_deps_expr(dev_deps, dev_cdeps, 4)},")
                if dev_pdeps or dev_cpdeps:
                    t_lines.append(f"    proc_macro_deps = {fmt_deps_expr(dev_pdeps, dev_cpdeps, 4)},")
                if dev_aliases:
                    al = ", ".join(f'"{k}": "{v}"' for k, v in sorted(dev_aliases.items()))
                    t_lines.append(f"    aliases = {{{al}}},")
                t_lines.append(")")
                rules.append("\n".join(t_lines))

                test_lbl = f"//{pkg_dir_rel}:{test_name}"
                default_unit_test_labels.append(test_lbl)
                if name in GATE_UNIT_TEST_CRATES:
                    gate_test_labels.append(test_lbl)

        for bt in bin_targets:
            loads_rust.add("rust_binary")
            bin_name = bt["name"].replace("-", "_")
            if bin_name == lib_rule_name:
                bin_name = bin_name + "_bin"
            deps, cdeps, pdeps, cpdeps, aliases = collect_deps(pkg, {None})
            if lib_rule_name:
                deps.append(":" + lib_rule_name)
            if build_script_label:
                deps.append(build_script_label)
            bin_src_rel = Path(bt["src_path"]).resolve().relative_to(pkg_dir).as_posix()
            b_lines = [
                "rust_binary(",
                f'    name = "{bin_name}",',
                '    srcs = glob(["src/**/*.rs"]),',
                f'    crate_name = "{bt["name"].replace("-", "_")}",',
                f'    crate_root = "{bin_src_rel}",',
                f'    edition = "{bt["edition"]}",',
                f'    version = "{version}",',
            ]
            if active_feats:
                b_lines.append(f"    crate_features = {fmt_list(active_feats, 8)},")
            if name in OPT3_LOCAL_CRATES:
                b_lines.append('    rustc_flags = ["-Copt-level=3"],')
            if compile_data_labels:
                b_lines.append(f"    compile_data = {fmt_list(sorted(set(compile_data_labels)), 8)},")
            if deps or cdeps:
                b_lines.append(f"    deps = {fmt_deps_expr(deps, cdeps, 4)},")
            if pdeps or cpdeps:
                b_lines.append(f"    proc_macro_deps = {fmt_deps_expr(pdeps, cpdeps, 4)},")
            if aliases:
                al = ", ".join(f'"{k}": "{v}"' for k, v in sorted(aliases.items()))
                b_lines.append(f"    aliases = {{{al}}},")
            b_lines.append(")")
            rules.append("\n".join(b_lines))

        header = ['"""Generated by tools/bazel/sync_crates.py from Cargo.toml."""\n']
        if loads_cargo:
            syms = ", ".join(f'"{s}"' for s in sorted(loads_cargo))
            header.append(f'load("@rules_rust//cargo:defs.bzl", {syms})')
        if loads_rust:
            syms = ", ".join(f'"{s}"' for s in sorted(loads_rust))
            header.append(f'load("@rules_rust//rust:defs.bzl", {syms})')
        header.append('\npackage(default_visibility = ["//visibility:public"])\n')
        pkg_build_contents[pkg_dir_rel] = "\n".join(header) + "\n" + "\n\n".join(rules) + "\n"

    for pkg_dir_rel, body in pkg_build_contents.items():
        exps = sorted(exports_by_pkg.get(pkg_dir_rel, set()))
        if exps:
            exp_block = f"exports_files({fmt_list(exps, 4)})\n\n"
            marker = 'package(default_visibility = ["//visibility:public"])\n\n'
            body = body.replace(marker, marker + exp_block, 1)
        (ROOT / pkg_dir_rel / "BUILD.bazel").write_text(body)

    root_exps = sorted(exports_by_pkg.get("", set()) | {"Cargo.lock"})
    root_build = [
        '"""Root Bazel targets for Exact (generated by tools/bazel/sync_crates.py)."""\n',
        'package(default_visibility = ["//visibility:public"])\n',
        f"exports_files({fmt_list(root_exps, 4)})\n",
        "# Exact's 7 blocking-gate unit test suites (scripts/gate.mjs).",
        "test_suite(",
        '    name = "gate_unit_tests",',
        f"    tests = {fmt_list(sorted(gate_test_labels), 8)},",
        ")\n",
        "# All workspace default-member libraries (equivalent to `cargo check` default workspace).",
        "filegroup(",
        '    name = "default_libs",',
        f"    srcs = {fmt_list(sorted(default_lib_labels), 8)},",
        ")\n",
        "# All workspace default-member `--lib` unit test suites.",
        "test_suite(",
        '    name = "default_unit_tests",',
        f"    tests = {fmt_list(sorted(default_unit_test_labels), 8)},",
        ")\n",
    ]
    (ROOT / "BUILD.bazel").write_text("\n".join(root_build))

    # Write bazel/crates.MODULE.bazel pointing at the clean isolated manifest.
    crates_mod = [
        '"""Generated by tools/bazel/sync_crates.py from Exact\'s Cargo.lock."""\n',
        'crate = use_extension("@rules_rust//crate_universe:extensions.bzl", "crate")\n',
        "crate.from_cargo(",
        '    name = "crates",',
        '    cargo_lockfile = "//bazel/deps:Cargo.lock",',
        '    manifests = ["//bazel/deps:Cargo.toml"],',
        ")\n",
        "# Match Cargo.toml [profile.dev.package.\"*\"] opt-level = 3 for hot external crates.",
        "[",
        "    crate.annotation(",
        "        crate = name,",
        '        repositories = ["crates"],',
        '        rustc_flags = ["-Copt-level=3"],',
        "    )",
        f"    for name in {fmt_list(sorted(n for n in OPT3_EXTERNAL_CRATES if n in resolved_ext_names), 8)}",
        "]\n",
        'use_repo(crate, "crates")\n',
    ]
    (ROOT / "bazel" / "crates.MODULE.bazel").write_text("\n".join(crates_mod))

    print(
        f"Generated {len(pkg_build_contents)} crate BUILD.bazel files, "
        f"{len(ext_pkg_ids)} direct external crates in bazel/deps/Cargo.toml."
    )
    print(f"Gate unit tests ({len(gate_test_labels)}): {sorted(gate_test_labels)}")
    print(f"Default libs: {len(default_lib_labels)}, default unit tests: {len(default_unit_test_labels)}")


if __name__ == "__main__":
    main()
