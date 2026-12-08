# Historical best bid and ask

The local sample contains Binance USD-M BTCUSDT perpetual best quotes from February 2 and March 2, 2024. Each day covers the first 10 seconds of every hour from 01:00 to 23:00 UTC. Each interval includes its start and excludes its end. These dates coincide with the first two evaluation folds of the pinned BTC study. Midnight is excluded because publication and transaction dates can straddle daily archive boundaries.

The importer verifies both daily `bookTicker` ZIPs against pinned exchange checksums. It retains every update published in the 46 selected intervals. The resulting local Parquet contains 193,866 updates. The generated `manifest.json` binds the archive hashes, compatible hourly market revision, selected windows, row counts, clock convention and Parquet hash.

Prices are USDT per BTC and displayed sizes are BTC. Parquet preserves the CSV's eight decimal places, exchange update ID, transaction time and publication time. The replay clock uses the exchange publication time in milliseconds. Tied publication times use increasing exchange update IDs. Transport latency to an individual trader is unobserved. These are top-of-book observations for simulated market orders. A quote alone cannot establish queue position or how long liquidity would have remained available.

## Reproduce

From the project directory with its pinned Python dependencies, use the commands below. The first command retrieves up to 475,185,501 compressed bytes from Binance when the two ZIPs are missing. Omit `--download` to rebuild from previously downloaded archives. The fill comparison reads the generated local projection when the trial's hourly market revision matches the manifest.

```powershell
python replay/quotes/build.py --archives "$env:TEMP" --download
python -m unittest -v replay.quotes.test_quotes
```

The adapter verifies the manifest revision and Parquet bytes before reading quotes. For a known set of order clocks it loads the exact matching update groups into the Rust comparison, preserving ties and interval boundaries. An independent source check in the test pins one update's timestamp, ID, both prices and both sizes against the original CSV.
