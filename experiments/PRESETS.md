# Register study inputs

A research preset pins an hourly BTCUSDT USD-M perpetual tape, source manifest, feature graph, chronological study and target settings, development-period declaration, and execution profile. Blackglass copies those files, assigns a preset revision, and exposes the same preset in browser, MCP and CLI. Jobs retain their own frozen input snapshots.

## Add a local preset

Copy `experiments/example.json` as a starting point. Set the six `inputs` paths relative to your new JSON (or use absolute local paths). Supply a matching tape/source-manifest pair, the causal graph, UTC study settings (including target parameters and observed label availability conventions), development period roles, and the execution profile. `walkforward/study.json` shows the supported settings. Then, from the lab directory:

```powershell
python -B experiments/register_preset.py my-btc-study path/to/study-bundle.json
```

Set the study’s training start to the UTC start date of its tape. To start training later, register a tape and matching source manifest trimmed to that date. Open a fresh browser page or query the MCP catalog again. The local registrar rejects mismatched hashes, non-hourly or incomplete BTC mark/trade data, missing exact eight-hour settlement records, out-of-range folds and target parameters. Engine checks still apply to actual fits and replays. A preset ID is immutable through registration; use a new ID for a new revision. The browser and MCP accept only registered IDs and exact revisions. Retain the preset folder to duplicate older configurations. Published studies remain inspectable from their saved inputs and stage cache.

Presets use hourly BTC perpetual data and can select and parameterize each of the three target families once per job. An MCP client can call `study_catalog`, select the registered preset's defaults, then validate and launch with a new request key. Keep both `preset_id` and `preset_revision` intact.
