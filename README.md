# Blackglass

Blackglass is a local strategy research workbench. Combine markets in visual indicator and target graphs, inspect when each output becomes available, and test trading rules against a pinned dataset and execution profile. The browser, Python CLI, and stdio MCP bridge use the same local Rust service.

![Blackglass displaying hourly candles, a crossover signal, and the graph that produced it on synthetic BTC data](packaging/chart-workspace.png)

## Run Blackglass

### Windows

Download the [prebuilt Windows x64 ZIP](https://github.com/BlaaSwe/Blackglass/releases/download/v0.1.0-rc6/blackglass-0.1.0-rc6-windows-x64.zip), extract it to a writable folder and double-click **Open Blackglass.cmd**. The download includes the Python runtime and synthetic demo and can start offline.

For a source checkout, install **uv**, **Rust 1.98.1 or newer with Cargo**, and the **Visual Studio C++ Build Tools** with the Windows SDK. Run these commands from the repository directory using PowerShell. [Install uv](https://docs.astral.sh/uv/getting-started/installation/)

```powershell
uv sync --locked --no-dev
uv run --locked --no-dev serve.py
```

### Linux and macOS

Install uv, Rust 1.98.1 or newer with Cargo, and a native C compiler. Run the same commands from the repository directory.

```sh
uv sync --locked --no-dev
uv run --locked --no-dev serve.py
```

uv uses Python 3.12 by default and installs the pinned packages from `uv.lock`. On first launch, `serve.py` builds the locked Rust dependencies and generates a synthetic Parquet demo. Open Blackglass after it prints the local address. Use `uv run --locked --no-dev serve.py --skip-build` after compiling, and add `--port 8766` if port 8765 is occupied. The demo runs offline once the dependencies are installed. [Open Blackglass](http://127.0.0.1:8765/)

## Try the three starter graphs

Open **Graph Studio → Examples**, choose an example, and select **Open editable copy**. Start with one change and record both versions to compare them on the same window.

| Example | What to try |
| --- | --- |
| **Price and its average** | Lengthen the trailing average to see how quickly it follows a turn. |
| **EMA crossover** | Change the neutral band and inspect where the signal goes flat. |
| **Regime and outcome study** | Advance the replay clock to see when forward-return, first-touch, and keep/reject targets become available. |

Use **Signals & targets** to add an EMA spread, forward return, first-barrier label, or low-pass change. Use **Plot** or **Axes** to place a series alongside price. The node library groups related operations. **Arrange** orders the canvas from inputs to outputs, and **Outputs** lets you assign each series a role and an optional color. Those settings travel with an exported strategy.

In **Node Workshop**, define inputs and parameters, enter a formula such as `tanh(zscore(price, period))`, and preview it with **Live test**. Use **Save node** to create a revision and **Use in graph** to add it to the current graph. Chart panes, recorded results, session replay and **Compare runs** let you examine how an edit changes the output over time. [Starter examples](examples/README.md)

## Work with several markets

Open **Markets** in the sidebar, choose **5m** or **1h** for the pair, then download Binance spot history or import a CSV. **Use in graphs** controls your browser's working set. Check **Auto-refresh** to start fetching closed candles for that tape. The local Blackglass service saves those selections and keeps checking while it is running, even if the browser is closed. **Refresh selected** starts a check immediately.

Binance spot downloads verify the checksums of completed UTC months. Refresh uses the exchange clock and requests only missing ranges and new closed candles. Large gaps can take several checks. CSV and demo tapes are fixed. [Binance public archive](https://github.com/binance/binance-public-data) · [Binance public market API](https://github.com/binance/binance-spot-api-docs/blob/master/faqs/market_data_only.md)

Newly observed candles create an immutable snapshot. The working set follows the updated tape, and saved graphs keep the revisions they already reference. Snapshots stay on disk to keep those earlier revisions reproducible.

In **Graph Studio**, open **Market** above the chart. **Use as primary** changes the candles, date range and execution instrument. **Add series** plots a field from another tape. Try adding ETH and SOL closes to a BTC graph and connecting their return series to a correlation node. Use **Axes** to arrange the series.

The demo includes synthetic BTC/USDT, ETH/USDT and SOL/USDT. For CSV import, supply `time,open,high,low,close,volume` in UTF-8. Times must align with the selected timeframe. Use explicit ISO time offsets or Unix seconds or milliseconds. Select **Bar open** if the timestamps refer to the candle open. The importer accepts pairs such as EUR/USD and files up to 12 MiB.

```sh
uv run --locked --no-dev market_import.py binance-spot --base ETH --quote USDT --timeframe 5m --month 2024-01
uv run --locked --no-dev market_import.py import eurusd.csv --id eur-usd --instrument EUR/USD --venue "Local feed" --base EUR --quote USD --timestamp-convention open
```

New tapes are stored as immutable Parquet under `data/markets/<id>/`. Choose a new ID to install a revised CSV. Graphs align same-timeframe series on exact UTC close timestamps, keep missing bars null, and pin the revisions in saved work and strategy exports. Backtests trade the chosen primary instrument and can use signals from several markets.

## Choose a research workflow

Open **Graph Studio → Strategy Builder** to assign an entry, exit, and optional stops. Use **Build entry signal** or **Build exit condition** to add editable nodes, or choose a node that is already in your graph. The exit row shows its connected nodes so you can jump straight to settings like the EMA window or threshold. Use **Backtest this setup** to carry the current assignments into Backtest.

To build from scratch, add **Market series** in the node library, connect a calculation, then use **Entry signal** and **Exit condition** under **Strategy rules**. Each uses the selected series as its starting input. Choose the comparison and level, then select **Add rule** to wire the nodes and assign the Backtest role automatically. A simple example is RSI above 55 for entry and below 45 for exit. Spot replay runs long/flat.

Open **Advanced conditions** to compare two graph series or add more conditions. **All conditions** requires each comparison to be true. **Any condition** requires at least one. Both wait for all inputs to be available. Set **Fire** to use an active condition on each bar or just the transition from false to true. For example, enter when close is above its EMA and RSI exceeds 55, then exit when either close falls below the EMA or RSI falls below 45. The comparisons and their logic appear as editable graph nodes.

In compatible legacy BTC 5m graphs, **Use existing rules** brings the entry and stop outputs into Strategy Builder. Save the graph to keep those assignments.

The node library's **Node purpose** filter groups operators by entry, exit, protective stop, signal modifier, and research target. A node can appear under more than one purpose.

| Workspace | Use it to |
| --- | --- |
| **Graph Studio / Signal Replay** | Trace a formula or label across candles and check coverage and availability. Record graph outputs before comparing versions. |
| **Backtest** | Simulate a fixed strategy. Inspect the trades, fees, slippage, stops, and execution chart. |
| **Backtest → Parameter search** | Search and select graph or execution settings in chronological training folds. Explore an exact grid, a seeded random sample, a genetic algorithm, or Bayesian TPE. |
| **Experiments** | Fit and compare forecast targets using a separate hourly perpetual tape. Inspect per-fold forecasts and the execution ledger. |

The backtester checks which outputs were observable at the decision time. Expose a causal signal or exit condition in Graph Studio, then select the output in Backtest. A positive exit label requests a fill at the next eligible open. With a separate exit selected on spot, a neutral entry signal can keep the existing position open.

| Backtest profile | Supported execution assumptions |
| --- | --- |
| **5m and 1h spot** | One registered primary asset or its quote-currency cash, next-open replay, and a fixed percentage stop. Other markets at the same timeframe can feed signals. |
| **Five-minute perpetual** | Long and short trades on a compatible local tape, next-open entries, initial and trailing stops, and a five-minute mark-open proxy for funding. A trailing stop can use a graph's price level. It only tightens, and the update takes effect after the decision bar closes. |

Parameter search records the selected settings before evaluating later dates. Review the dated plan, fill assumptions, coverage, and reports for statistical tests and correlations. [Parameter search guide](experiments/BACKTEST-SWEEPS.md)

To try the forecasting workflow, open **Experiments → New study → Import setup** and select the companion study. It compares three target definitions across two chronological folds for 24 synthetic trials. Each completed trial shows forecasts, exposure, and its ledger. [Companion study setup](examples/regime-target-study.json)

## Data and privacy

- **Demo data.** The source includes a generator for 4,368 hours per synthetic spot market and 546 synthetic funding events on a separate perpetual tape.
- **Optional perpetual data.** Use `uv run --locked --no-dev experiments/pin_intraday.py --fetch` to obtain the checksum-pinned five-minute perpetual files for compatible graphs, or register a verified hourly perpetual tape with its provenance and UTC fold settings. Downloads are stored locally. [Preset registration](experiments/PRESETS.md)
- **Local records.** Saved graphs, nodes, recorded runs, and backtest or study jobs live under `data/` by default. Chart and workspace preferences live in browser storage. Git ignores market archives, local run stores, build output, and `.quant.json` exports. Keep private strategies and their outputs in your local workspace.
- **Execution comparison.** A completed hourly experiment can show next-open fills on its perpetual mark chart. Historical bid/ask comparison requires a compatible market revision and the optional pinned quote sample. [Quote coverage and reproduction](replay/quotes/README.md)

Blackglass listens on `127.0.0.1` for use on the same machine. The browser and automation interfaces can read local research and save records through the running service. Market views, fills, and funding are for research and simulated execution.

## Share a strategy or formula

- Open **Graph Studio → Share or import → Download strategy** to export the current graph and any referenced indicator formulas. In Backtest, **Share strategy** can also include dates, signals, fees, and stops.
- Open **Node Workshop → Share or import → Download indicator** to share one reusable formula.
- In either workspace, choose **Share or import**, select the `.quant.json` file, review it, and confirm the local copy. Earlier `.quant.json` files use the same import flow.

Recipients can read and edit the formulas in a share file. They run it against their own data. A strategy pinned to a specific tape requires that tape locally.

## CLI, HTTP and MCP

Run these commands from the repository directory with Blackglass already running. They show the dataset, list starter templates, and check the local MCP bridge.

```sh
uv run --locked --no-dev quant.py datasets
uv run --locked --no-dev quant.py templates
uv run --locked --no-dev check_mcp.py --url http://127.0.0.1:8765
```

Run `uv run --locked --no-dev quant.py --help` for formula testing, graph validation, preview, recording, and inspections. `uv run --locked --no-dev experiments/cli.py --help` lists the separate commands for study configuration, launches, and results.

Open **More tools → AI & API** for MCP client configuration. The bridge starts via `uv run --locked --no-dev mcp_server.py --url http://127.0.0.1:8765`. Use `datasets` to discover installed graph tapes and their revisions. For walk-forward jobs, use `study_catalog` to discover available presets and `study_validate` to check a configuration before launch. [OpenAPI document](web/openapi.json)

## Development and verification

The Rust graph, market, and replay engine lives in `src/`. The browser assets are in `web/`, and the study runner and Python tests are in `experiments/`. Use the source checkout's Python environment for the smoke test.

Install the locked development dependencies with `uv sync --locked`. The browser tests also require `uv run --locked python -m playwright install chromium`.

```sh
cargo test --release --locked
cargo build --release --locked
uv run --locked packaging/smoke.py --launch
```

Run the smoke test from a clean checkout with the pinned Python dependencies installed. It starts a temporary local server, generates the demo, and checks the starter graphs, companion study and result digest, spot ledger, and MCP discovery. The GitHub Actions workflow also runs JavaScript and Chromium test suites. [CI workflow](.github/workflows/ci.yml)

## Build downloads

Run `uv run --locked --no-dev packaging/build_release.py` to build the source ZIP. On x64 Windows, add `--windows` to build **blackglass-0.1.0-rc6-windows-x64.zip** with the two release binaries, a bundled Python runtime, and generated demo data. The Windows build uses uv to install pinned runtime dependencies and Cargo with Rust's `rust-docs` component for notices. The packaging script uses a source allowlist and writes SHA-256 receipts in `dist/`.

Blackglass is distributed under the MIT license. [MIT license](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)
