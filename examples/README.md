# Starter examples

Start the lab, then open a link below or choose a graph from **Starter examples** in Graph Studio. Each link opens an editable draft with 14 days of hourly observations from the current tape. Use **Fork graph** to name a variation and **Record run** to keep a snapshot.

| Example | What to look at | First edit |
| --- | --- | --- |
| [Simple · Price and its average](http://127.0.0.1:8765/?starter=starter-price-average#studio) | BTC close and a trailing 12-hour mean share the price axis. | Change the mean to 48 hours and watch how quickly it follows turns in price. |
| [Traditional TA · EMA crossover](http://127.0.0.1:8765/?starter=starter-ema-crossover#studio) | A 12-hour and a 26-hour EMA produce a long, flat or short side. Inspect the same hour on both the price plot and the side plot. | Increase the neutral band on the crossover node to see the flat zone around a crossing. |
| [Advanced · Regime and outcome study](http://127.0.0.1:8765/?starter=starter-regime-lab#studio) | Two embedded formulas and a volatility-scaled EMA spread let you compare a close-time side with six-hour return, first-touch and keep/reject labels. | Turn on **Replay**, select an hour, and advance six bars. The future-dependent outputs become available on their own schedules. |

Use **Axes** to place any outputs on a shared plot. **Arrange** orders the graph from inputs to outputs. To compare parameter choices over a common window, record two versions and open **Compare runs**. Exporting a graph includes its custom formulas.

The chart defaults to hourly candlesticks on a new pane. Move the crosshair to inspect the UTC hour and its open, high, low, close and volume. Use **Price display** to switch to **Close line**. The square in a pane header expands the chart or graph editor across the grid. Press **Esc** to restore the previous layout. Existing workspaces keep their pane positions. To apply the new chart-first arrangement there, choose **Layout → Reset pane sizes**.

With the advanced graph open, try **Parameter sweeps** on the regime node’s `side.band` parameter using `0.4, 0.8, 1.2`. Open the resulting recordings in **Compare runs** and inspect an hour where one threshold went flat. For an AI client, use `get_template` with `starter-regime-lab` and `preview` to inspect the same graph through the local MCP bridge.

## Run the advanced companion study

1. In **Experiments**, open **New study** if a completed job is selected. Choose **Import setup** and open the [target timing and execution setup](regime-target-study.json).
2. Check the dataset and period in the form, then run. This example compares forward log return, first barrier hit and delayed low-pass change at six hours. Twelve configurations over two chronological folds produce 24 trials. The settings use 1× and 2× leverage, immediate or one-hour delayed execution, and assumed fees and slippage.
3. Open a trial to inspect forecasts, exposure and its ledger. Duplicate the setup to change a horizon or execution assumption.

The graph examples use the chart’s spot tape. The companion study fits the runner’s pinned causal features on its separate perpetual tape. Its predictions and execution ledger belong to that fitted model. The shareable demo supplies synthetic inputs. The local historical setup identifies its venue and revisions in the study manifest.
