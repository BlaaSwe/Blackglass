# Walk-forward parameter search

Open **Backtest**, select a saved graph or the current Studio draft, set execution costs and choose **Parameter search**. Add the values or stepped ranges you want to explore. Review the dated plan, freeze it and run. The job records the graph, custom node definitions, tape, execution engine, sampled configurations and selection rule. [Open the local workspace](http://127.0.0.1:8765/#backtest/sweep)

## Choosing the next candidate

The candidate budget applies to each fold. All three methods start with the same eight distinct seeded configurations, or the entire budget when it is smaller. Choose more than eight to exercise guided proposals. Every fold starts with a fresh optimizer. The seed, search space, selection rule and software versions are frozen at registration.

| Candidate selection | How the next settings are chosen |
|---|---|
| Random | Draw uniformly without replacement, independently of training scores. |
| Genetic algorithm (GA) | Select parents using their training scores, combine their parameter values and mutate individual choices. |
| Bayesian (TPE) | Use Optuna to propose settings from previously observed training scores. A duplicate proposal gets an unseen seeded replacement. |

The same configuration is scored at most once per stage within a fold. The trace records each proposal, its source, its score and its fold-local ordinal. Ordinals break ties. GA and TPE use seeded draws while eligible training evidence is insufficient. New combinations can differ by fold. The frozen plan contains the known starting candidates and the verified report contains the realized configurations. [Optuna TPE](https://optuna.readthedocs.io/en/v4.1.0/reference/samplers/generated/optuna.samplers.TPESampler.html)

## Choosing the training schedule

**Full training** replays every proposal from the fold’s training start through its cutoff. GA and TPE receive that full-window score before proposing the next configuration. The first fold needs at least seven training days.

**Screening** scores proposals on the first half of the training days. Only those early scores guide further proposals. The strongest eligible half, rounded up, restart from flat on the full training period. The first fold needs at least 14 training days. A candidate cut at the first stage can still be the fixed evaluation comparator.

Both schedules rank by mean daily net log growth, calculated as `ln(final equity / initial equity) / training days`, with at least one closed trade and identical costs. A failed training replay prevents selection for that fold. The runner freezes the full-training winner before the evaluation starts. After the elapsed embargo, it evaluates the winner and the fixed first seeded candidate, sharing one replay if they coincide. Only the winner enters the optional final check.

Up to 12 axes can specify choices or inclusive stepped ranges. The space must fit an exact JavaScript integer. Jobs allow up to 3,500 scheduled replays. The review shows the maximum, including confirmation. Statistical tests and correlations use matched development evaluation days for the selected policy and its fixed comparator. The coverage and Holm-adjustment details are in the report. Earlier random-screening API requests using `method: successive_halving` retain their original semantics. [Successive halving](https://proceedings.mlr.press/v51/jamieson16.html)

## Exact grid

Pick up to five axes with 2–32 combinations. An axis can change a declared numeric graph parameter or a setting supported by its execution profile. The 5m perpetual profile supports side, session, signal and protective stop outputs and multipliers. Hourly cash spot supports signal output and percentage stop. Fees, slippage and initial capital are common across candidates. To study a different cost assumption, freeze another sweep. The report records earlier local sweep and backtest windows that overlap the requested dates.

The window uses full UTC days with an exclusive end. The first formation period needs at least seven days. The grid supports 2–8 expanding folds. The embargo removes at least one elapsed day between the formation cutoff and the evaluation start. Each segment starts flat and closes its position within its own boundaries. Causal indicators can use observations preceding the segment. Earlier evaluated days can enter later formation once their outcomes are known. The replay verifies the graph signals and active stops have zero lookahead. [Rolling-origin evaluation](https://otexts.com/fpp3/toolbox.html#time-series-cross-validation)

On each fold the engine chooses the highest mean daily log growth after costs among candidates with a closed trade during formation. The predeclared grid order resolves ties. A failed formation replay prevents a selection for that fold. The worker commits the selection to disk before running any candidate on that fold’s subsequent evaluation dates. An optional final segment has its own embargo and formation selection. Only the single selected candidate is replayed there. Its observations stay out of the statistical tests and correlations.

## Reading the exact-grid report

- **Fold selections** shows each preselected configuration, its later result and the selected policy’s compounded equity on the common evaluation-day clock. An incomplete path has no aggregate return or drawdown. The final check appears separately.
- **Statistical tests** reports arithmetic mean net daily return against cash earning zero, a pointwise 95% confidence interval, and raw and Holm-adjusted two-sided p-values. The deterministic moving-block bootstrap takes 4,095 draws with three-day blocks confined to individual continuous evaluation segments. It requires a complete series, at least 30 observed days, two folds and six days in each continuous segment. Flat or otherwise untestable series have no p-value. The adjustment includes all declared candidates and the adaptive selected policy. It applies within this registration. The inference conditions on the observed formation choices and assumes short-range dependence. [Block bootstrap for dependent observations](https://doi.org/10.1214/aos/1176347265) · [Holm adjustment](https://stat.ethz.ch/R-manual/R-devel/library/stats/html/p.adjust.html)
- **Correlations** compares pairs of candidates on the same UTC evaluation days. Pearson measures linear co-movement, and Spearman uses average ranks for ties. The table gives paired and missing day counts. Numeric parameter sensitivity is a descriptive rank correlation across candidates. Multiple axes can influence it.
- **Trial ledger** includes successful and failed replays, long/short counts, costs, turnover and identifiers. The JSON export includes daily returns and full per-side net contributions. **Chart** reproduces a completed trial on the frozen inputs, verifies its signals, fills, stops and equity against the original evidence digest, and opens it in Backtest. After the chart is saved it can be reopened independently of the current data. A changed input or build prevents a new chart reproduction against old evidence.

The market and fill assumptions are those of the selected backtester. The 5m breakout uses modeled next-open entries and a five-minute mark-open funding proxy. Hourly spot holds BTC or cash and has zero funding. Both price series and transactions belong to the same instrument within a replay.

## Reproducibility and prior exposure

Reopening or submitting the same frozen plan returns its existing job. Stop requests take effect at a replay boundary. **Retry frozen plan** restarts a stopped attempt from the beginning with the same pins. Each attempt keeps its progress and trial receipts. The worker stores the final trials and daily returns in a verified Parquet report. **Export report** verifies the published SHA-256 before downloading JSON. Data lives under `data/backtests/sweeps`, or under `sweeps` in the configured `QUANT_LAB_BACKTEST_HOME`.

The exposure record covers earlier jobs saved in these local stores. It includes overlapping backtests, declared sweep sizes and recorded study evaluation windows for the instrument. A researcher can inspect charts elsewhere, encode past observations in a graph, alter local files or repeat searches across workspaces. A local checksum can reveal inconsistent files, but anyone with write access to the whole store could replace the records and their checksums. Historical results here are walk-forward development evidence. A prospective test requires freezing the design before the confirmation observations exist and preserving the registration independently.

## Scripted use

Run this example from the lab directory with the synthetic demo running. It searches the EMA crossover template on the hourly spot tape. The same HTTP routes serve the browser.

```python
import time
from quant import Client

lab = Client("http://127.0.0.1:8765")
graph = next(row["graph"] for row in lab.call("/templates.json") if row["id"] == "starter-ema-crossover")
request = {
    "graph": graph,
    "settings": {"signal":"side","start":"2024-04-02","end":"2024-06-30","fee_bps":4,"slippage_bps":2},
    "spec": {
        "axes": [
            {"key":"node.fast.window","range":{"start":6,"stop":20,"step":2}},
            {"key":"setting.stop_pct","values":[1,2,3]},
        ],
        "search":{"method":"ga","training":"full","budget":12,"seed":42},
        "fold_count":2, "test_days":14, "embargo_days":1,
    },
}
base = "/api/backtest-sweeps"
plan = lab.call(base + "/plan",request)
job = lab.call(base,{**request,"plan_id":plan["plan_id"]})
path = base + "/" + job["id"]
while job["state"] in ("queued", "running"):
    time.sleep(0.5)
    job = lab.call(path)
if job["state"] != "completed":
    raise RuntimeError(job)
report = lab.call(path+"/report")
print("http://127.0.0.1:8765/#backtest/sweep/"+job["id"], report["counts"])
```

The status response includes the SHA-256 of the exact HTTP report body (UTF-8 JSON with a trailing newline). `GET /api/backtest-sweeps/{id}/plan` returns the registration. `GET /api/backtest-sweeps/{id}/audit` lists attempts and their terminal trial receipts. During a running attempt the UI exposes progress and withholds its results until publication.
