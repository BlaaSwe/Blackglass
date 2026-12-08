# Blackglass

Blackglass is a local Bitcoin strategy research workbench. Build visual indicator and target graphs, inspect when each output becomes available, and test trading rules against a specific dataset and execution profile. The browser, Python CLI, and stdio MCP bridge use the same local Rust service.

![Blackglass displaying hourly candles, a crossover signal, and the graph that produced it on synthetic BTC data](packaging/chart-workspace.png)

## Run Blackglass

### Windows

For a source checkout, install **64-bit Python 3.11 or newer**, **Rust 1.98.1 or newer with Cargo**, and the **Visual Studio C++ Build Tools** with the Windows SDK. Run these commands from the repository directory using PowerShell.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe serve.py
```

If you have the prebuilt Windows ZIP, extract it to a writable folder and double-click **Open Blackglass.cmd**. The launcher can prepare the Python environment and reuse an existing Blackglass process from the same directory.

### Linux and macOS

Install Python 3.11 or newer, Rust 1.98.1 or newer with Cargo, and a native C compiler. Run these commands from the repository directory.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python serve.py
```

On first launch, `serve.py` builds the locked Rust dependencies and generates a synthetic Parquet demo. Open Blackglass after it prints the local address. Once you've built the binaries, use `serve.py --skip-build` for subsequent starts and `--port 8766` if port 8765 is already in use. The demo runs offline after dependencies are installed. [Open Blackglass](http://127.0.0.1:8765/)

## Try the three starter graphs

Open **Graph Studio → Examples**, choose an example, and select **Open editable copy**. Start with one change and record both versions to compare them on the same window.

| Example | What to try |
| --- | --- |
| **Price and its average** | Lengthen the trailing average to see how quickly it follows a turn. |
| **EMA crossover** | Change the neutral band and inspect where the signal goes flat. |
| **Regime and outcome study** | Advance the replay clock to see when forward-return, first-touch, and keep/reject targets become available. |

Use **Signals & targets** to add an EMA spread, forward return, first-barrier label, or low-pass change. Use **Plot** or **Axes** to place a series alongside price. The node library groups related operations. **Arrange** orders the canvas from inputs to outputs, and **Outputs** lets you assign each series a role and an optional color. Those settings travel with an exported strategy.

In **Node Workshop**, define inputs and parameters, enter a formula such as `tanh(zscore(price, period))`, and preview it with **Live test**. Use **Save node** to create a revision and **Use in graph** to add it to the current graph. Chart panes, recorded results, session replay and **Compare runs** let you examine how an edit changes the output over time. [Starter examples](examples/README.md)

## Choose a research workflow

| Workspace | Use it to |
| --- | --- |
| **Graph Studio / Signal Replay** | Trace a formula or label across candles and check coverage and availability. Record graph outputs before comparing versions. |
| **Backtest** | Simulate a fixed strategy. Inspect the trades, fees, slippage, stops, and execution chart. |
| **Backtest → Parameter search** | Search and select graph or execution settings in chronological training folds. Explore an exact grid, a seeded random sample, a genetic algorithm, or Bayesian TPE. |
| **Experiments** | Fit and compare forecast targets using a separate hourly perpetual tape. Inspect per-fold forecasts and the execution ledger. |

The backtester checks which outputs were observable at the decision time. Expose a causal signal or exit condition in Graph Studio, then select the output in Backtest. A positive exit label requests a fill at the next eligible open. With a separate exit selected on hourly spot, a neutral entry signal can keep the existing position open.

| Backtest profile | Supported execution assumptions |
| --- | --- |
| **Hourly spot** | BTC or cash, next-open replay, and a fixed percentage stop. |
| **Five-minute perpetual** | Long and short trades on a compatible local tape, next-open entries, initial and trailing stops, and a five-minute mark-open proxy for funding. A trailing stop can use a graph's price level. It only tightens, and the update takes effect after the decision bar closes. |

Parameter search records the selected settings before evaluating later dates. Review the dated plan, fill assumptions, coverage, and reports for statistical tests and correlations. [Parameter search guide](experiments/BACKTEST-SWEEPS.md)

To try the forecasting workflow, open **Experiments → New study → Import setup** and select the companion study. It compares three target definitions across two chronological folds for 24 synthetic trials. Each completed trial shows forecasts, exposure, and its ledger. [Companion study setup](examples/regime-target-study.json)

## Data and privacy

- **Demo data.** The source includes a generator for 4,368 hours of synthetic market data and 546 synthetic funding events. The spot demo supplies graph and spot backtest candles. Experiments uses a separate synthetic perpetual input with trade and mark prices.
- **Optional market data.** Use `python experiments/pin_intraday.py --fetch` to obtain the checksum-pinned five-minute perpetual files for compatible graphs, or register a verified hourly perpetual tape with its provenance and UTC fold settings. Downloads are stored locally. [Preset registration](experiments/PRESETS.md)
- **Local records.** Saved graphs, nodes, recorded runs, and backtest or study jobs live under `data/` by default. Chart and workspace preferences live in browser storage. Git ignores market archives, local run stores, build output, and `.quant.json` exports. Keep private strategies and their outputs in your local workspace.
- **Execution comparison.** A completed hourly experiment can show next-open fills on its perpetual mark chart. Historical bid/ask comparison requires a compatible market revision and the optional pinned quote sample. [Quote coverage and reproduction](replay/quotes/README.md)

Blackglass listens on `127.0.0.1` for use on the same machine. The browser and automation interfaces can read local research and save records through the running service. Market views, fills, and funding are for research and simulated execution.

## Share a strategy or formula

- Open **Graph Studio → Share or import → Download strategy** to export the current graph and any referenced indicator formulas. In Backtest, **Share strategy** can also include dates, signals, fees, and stops.
- Open **Node Workshop → Share or import → Download indicator** to share one reusable formula.
- In either workspace, choose **Share or import**, select the `.quant.json` file, review it, and confirm the local copy. Earlier `.quant.json` files use the same import flow.

Recipients can read and edit the formulas in a share file. They run it against their own data. A strategy pinned to a specific tape requires that tape locally.

## CLI, HTTP and MCP

Use the Python environment from setup and a running Blackglass instance. These commands show the dataset, list starter templates, and check the local MCP bridge.

```sh
python quant.py dataset
python quant.py templates
python check_mcp.py --url http://127.0.0.1:8765
```

Run `python quant.py --help` for formula testing, graph validation, preview, recording, and inspections. `python experiments/cli.py --help` lists the separate commands for study configuration, launches, and results.

Open **More tools → AI & API** for MCP client configuration. The bridge starts via `python mcp_server.py --url http://127.0.0.1:8765`. It can inspect graph templates, run previews, and follow walk-forward jobs. Use `study_catalog` to discover available presets and `study_validate` to check a configuration before launch. The app also serves the local OpenAPI schema. [OpenAPI document](web/openapi.json)

## Development and verification

The Rust graph, market, and replay engine lives in `src/`. The browser assets are in `web/`, and the study runner and Python tests are in `experiments/`. Use the source checkout's Python environment for the smoke test.

```sh
cargo test --release --locked
cargo build --release --locked
python packaging/smoke.py --launch
```

Run the smoke test from a clean checkout with the pinned Python dependencies installed. It starts a temporary local server, generates the demo, and checks the starter graphs, companion study and result digest, spot ledger, and MCP discovery. The GitHub Actions workflow also runs JavaScript and Chromium test suites. [CI workflow](.github/workflows/ci.yml)

## Build downloads

Run `python packaging/build_release.py` to build the source ZIP. On x64 Windows, add `--windows` to build **blackglass-0.1.0-rc6-windows-x64.zip** with the two release binaries and the generated demo data. The Windows build requires Cargo, the pinned Python dependencies, and Rust's `rust-docs` component for license notices. The packaging script uses a source allowlist and writes SHA-256 receipts in `dist/`.

Blackglass is distributed under the MIT license. [MIT license](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)
