"""Assemble the clean source and Windows x64 downloads from an explicit file inventory."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.1.0-rc6"
PREFIX = f"blackglass-{VERSION}"
WINDOWS_PYTHON = "cpython-3.12.13-windows-x86_64-none"
PRODUCT = {
    "": """.gitignore .gitattributes .python-version Cargo.toml Cargo.lock LICENSE THIRD_PARTY_NOTICES.md
           pyproject.toml uv.lock requirements.txt open_lab.ps1
           serve.py demo_data.py market_archive.py market_import.py refresh_data.py parquet_storage.py quant.py
           check_mcp.py mcp_server.py mcp_studies.py""",
    ".github/workflows": "ci.yml",
    "packaging": "README.md WINDOWS.md build_release.py smoke.py demo-study.json chart-workspace.png",
    "examples": "README.md regime-target-study.json",
    "src": """main.rs auto_refresh.rs engine.rs experiments.rs backtest_sweeps.rs formula.rs lib.rs market.rs nodes.rs perp_parquet.rs
              recordings.rs replay.rs replay_cli.rs replay_fills.rs spot_tape.rs store.rs strategy.rs vmd.rs""",
    "web": """analysis.css analysis.js app.js backtest.js backtest-sweep.js backtest.css backtest-chart.js backtest-chart.css chart-axes.js compare.css compare.js graph.css graph.js
              index.html lab.css layout.css layout.js legacy.js markets.js openapi.json pane-grid.css pane-grid.js strategy-panel.css strategy-panel.js strategy-recipes.js
              explore.css explore.js share-bundle.js share-ui.js share.css output-lab.css output-lab.js output-recipes.js output-style.js
              preview.js studies.css studies.js study-form.js study-results.css study-results.js
              templates.json workbench.css workshop.css workshop.js workspace-charts.js""",
    "experiments": """admission.py backtest_store.py backtest_workspace.py backtest_spot.py backtest_hawkes.py backtest_search.py optimizer_search.py optimizer_proposals.py search_replay.py backtest_sweep.py backtest_sweep_jobs.py backtest_statistics.py test_backtest_statistics.py cli.py decision_evidence.py fill_comparison.py example.json jobs.py migrate_offline.py
              migrate_stages.py native.py perp_files.py PRESETS.md record_tables.py register_preset.py
              runner.py spec.py stage_codec.py stage_parquet.py stages.py storage_compat.py tape_table.py
              web_bridge.py intraday_market.py intraday_replay.py pin_intraday.py intraday_noise_sources.json
              fetch_intraday_clock.py intraday_clock_market.py BACKTEST-SWEEPS.md test_backtest_workspace.py
              test_backtest_sweep.py test_backtest_search.py test_backtest_spot_exit.py test_perp_graph_controls.py
              test_optimizer_proposals.py test_optimizer_search.py test_backtest_registered_spot.py""",
    "replay": "compare.py",
    "replay/quotes": "__init__.py build.py test_quotes.py README.md",
    "replay/profiles": "one.json three.json",
    "walkforward": "features.json ledger.py study.py targets.py test_targets.py",
    "bench": "benchmark.py",
    "tests": """preview.test.js share-bundle.test.js output-recipes.test.js strategy-recipes.test.js test_interfaces.py
                test_node_order_browser.py test_starter_examples.py test_workshop_browser.py test_terminal_workspace.py
                test_output_lab_browser.py test_output_roles_browser.py test_explore_browser.py test_private_sharing.py
                test_research_api.py test_market_import.py test_multi_market_browser.py test_strategy_builder_browser.py""",
    "strategy_nodes": "install_hawkes.py hawkes_reference.py VMDPY_LICENSE.txt VOLATILITY_HAWKES_LICENSE.txt",
}

PUBLIC_TEMPLATES = {
    "low-pass", "starter-price-average", "starter-ema-crossover", "starter-regime-lab",
    "rolling-range", "forward-return", "three-targets", "risk-scaled", "range-breakout",
    "volume-gate", "future-excursions", "filter-delay", "meta-outcome", "triple-barrier",
}


def source_files():
    files = {"README.md": (ROOT / "packaging/README.md").read_bytes(),
             "Open Blackglass.cmd": (ROOT / "Open Blackglass.cmd").read_bytes()}
    for folder, names in PRODUCT.items():
        for name in names.split():
            path = ROOT / folder / name
            files[path.relative_to(ROOT).as_posix()] = path.read_bytes()
    templates = json.loads(files["web/templates.json"])
    public = [template for template in templates if template["id"] in PUBLIC_TEMPLATES]
    if {template["id"] for template in public} != PUBLIC_TEMPLATES:
        raise ValueError("A published starter graph is missing or renamed.")
    files["web/templates.json"] = (json.dumps(public, ensure_ascii=False, indent=2) + "\n").encode()
    return files


def cargo(env):
    executable = shutil.which("cargo") or str(Path(env.get("CARGO_HOME", "")) / "bin/cargo.exe")
    if not Path(executable).is_file():
        raise SystemExit("Install Cargo or set CARGO_HOME to the installed Rust toolchain.")
    return executable


def windows_app_files(source):
    build_files = {".gitignore", ".gitattributes", "Cargo.toml", "Cargo.lock", "requirements.txt", "serve.py"}
    files = {}
    for name, contents in source.items():
        path = Path(name)
        if name in build_files or path.name.startswith("test_"):
            continue
        if path.parts[0] in {".github", "src", "tests"}:
            continue
        if path.parts[0] == "bench" and name != "bench/benchmark.py":
            continue
        if path.parts[0] == "packaging" and name != "packaging/demo-study.json":
            continue
        files[name] = contents
    files["README.md"] = source["packaging/WINDOWS.md"]
    return files


def windows_python_files(work):
    uv = shutil.which("uv")
    if not uv:
        raise SystemExit("Install uv to assemble the Windows package's Python runtime.")
    install = work / "python"
    subprocess.run([uv, "python", "install", "--no-bin", "--no-registry",
                    "--install-dir", str(install), WINDOWS_PYTHON], cwd=ROOT, check=True)
    home = install / WINDOWS_PYTHON
    interpreter = home / "python.exe"
    requirements = work / "locked-requirements.txt"
    subprocess.run([uv, "export", "--locked", "--no-dev", "--no-emit-project",
                    "--format", "requirements-txt", "--output-file", str(requirements)],
                   cwd=ROOT, stdout=subprocess.DEVNULL, check=True)
    subprocess.run([uv, "pip", "install", "--require-hashes", "--no-deps", "--only-binary=:all:",
                    "--python", str(interpreter), "--target", str(home / "Lib/site-packages"),
                    "-r", str(requirements)], cwd=ROOT, check=True)
    subprocess.run([interpreter, "-I", "-B", "-c", "import numpy, optuna, pyarrow, tzdata"], check=True)
    files = {}
    for path in home.rglob("*"):
        relative = path.relative_to(home)
        if (not path.is_file() or path.name == ".lock" or path.suffix in {".pyc", ".pyo"}
                or set(relative.parts) & {"__pycache__", "Scripts", "tests"}
                or relative.parts[0] in {"include", "libs"}
                or relative.parts[:3] == ("Lib", "site-packages", "bin")):
            continue
        if path.is_symlink():
            raise ValueError(f"Unexpected linked Python runtime file: {relative}")
        files["runtime/python/" + relative.as_posix()] = path.read_bytes()
    return files


def windows_files():
    sys.path.insert(0, str(ROOT))
    from demo_data import DEMO_MARKET_FILES, FILES, bootstrap

    if os.name != "nt":
        raise SystemExit("Build the Windows package on x64 Windows with the MSVC Rust toolchain.")
    env = os.environ.copy()
    rust = cargo(env)
    if "host: x86_64-pc-windows-msvc" not in subprocess.check_output(
            [rust, "-vV"], text=True, env=env):
        raise SystemExit("The Windows ZIP requires the x86_64-pc-windows-msvc host.")
    target = ROOT / "target/product"
    env["CARGO_TARGET_DIR"] = str(target)
    env["CARGO_ENCODED_RUSTFLAGS"] = "\x1f".join([
        f"--remap-path-prefix={Path.home()}=/build/user", f"--remap-path-prefix={ROOT}=/build/quant-lab",
        "-Cstrip=symbols", "-Clink-arg=/Brepro", "-Ctarget-feature=+crt-static",
    ])
    subprocess.run([rust, "build", "--release", "--locked"], cwd=ROOT, env=env, check=True)
    files = {"target/release/" + name: (target / "release" / name).read_bytes()
             for name in ("btc-quant-lab.exe", "quant-replay.exe")}
    metadata = json.loads(subprocess.check_output([rust, "metadata", "--locked", "--format-version", "1",
                              "--filter-platform", "x86_64-pc-windows-msvc"], cwd=ROOT, env=env))
    notices = []
    for package in sorted(metadata["packages"], key=lambda p: p["name"]):
        if not package["source"]:
            continue
        folder = Path(package["manifest_path"]).parent
        slug = package["name"] + "-" + package["version"]
        licenses = [p for p in folder.rglob("*") if p.is_file() and
                    re.match(r"^(licen[sc]e|copying|notice|copyright)([-_.]|$)", p.name, re.I)]
        if not licenses:
            raise ValueError(f"No upstream notice found for {slug}")
        for path in licenses:
            files[f"licenses/crates/{slug}/" + path.relative_to(folder).as_posix()] = path.read_bytes()
        notices.append(f"{slug}  {package['license'] or 'see upstream license'}")
    files["licenses/crates.txt"] = ("\n".join(notices) + "\n").encode()
    rustc = Path(rust).with_name("rustc.exe")
    sysroot = Path(subprocess.check_output([rustc, "--print", "sysroot"], env=env, text=True).strip())
    docs = sysroot / "share/doc/rust"
    for path in [docs / "COPYRIGHT-library.html", *sorted((docs / "licenses").glob("*.txt"))]:
        files["licenses/rust/" + path.relative_to(docs).as_posix()] = path.read_bytes()
    with tempfile.TemporaryDirectory() as work:
        bootstrap(Path(work))
        for name in (*FILES, *DEMO_MARKET_FILES):
            files[name] = (Path(work) / name).read_bytes()
        files.update(windows_python_files(Path(work)))
    return files


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write_zip(path, files):
    content = dict(files)
    content["MANIFEST.sha256"] = "".join(f"{sha(v)}  {k}\n" for k, v in sorted(files.items())).encode()
    archive_paths = {PREFIX + "/" + k: v for k, v in content.items()}
    for name, data in archive_paths.items():
        for private in (str(ROOT), str(Path.home())):
            forms = {private, private.replace("\\", "/"), private.replace("\\", "\\\\")}
            if any(raw.encode().lower() in data.lower() or raw.encode("utf-16le").lower() in data.lower()
                   for raw in forms):
                raise ValueError(f"Local build path in {name}")
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=8) as archive:
        for name, data in sorted(archive_paths.items()):
            info = zipfile.ZipInfo(name, (2024, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (0o100644 if not name.endswith(".exe") else 0o100755) << 16
            archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=8)
    with zipfile.ZipFile(path) as archive:
        if set(archive.namelist()) != archive_paths.keys() or any(
                archive.read(k) != data for k, data in archive_paths.items()):
            raise ValueError(f"Archive verification failed: {path.name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--windows", action="store_true", help="also build a precompiled Windows x64 ZIP")
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    args.out.mkdir(exist_ok=True, parents=True)
    source = source_files()
    archives = {PREFIX + "-source.zip": source}
    if args.windows:
        archives[PREFIX + "-windows-x64.zip"] = {**windows_app_files(source), **windows_files()}
    with tempfile.TemporaryDirectory(dir=args.out) as temp:
        stage = Path(temp)
        checksums = []
        for name, files in archives.items():
            path = stage / name
            write_zip(path, files)
            checksums.append(f"{sha(path.read_bytes())}  {name}\n")
        for name in archives:
            os.replace(stage / name, args.out / name)
        previous_windows = args.out / (PREFIX + "-windows-x64.zip")
        if not args.windows and previous_windows.is_file():
            checksums.append(f"{sha(previous_windows.read_bytes())}  {previous_windows.name}\n")
        receipt = PREFIX + "-SHA256SUMS.txt"
        (stage / receipt).write_bytes("".join(checksums).encode())
        os.replace(stage / receipt, args.out / receipt)
    print("".join(checksums), end="")


if __name__ == "__main__":
    main()
