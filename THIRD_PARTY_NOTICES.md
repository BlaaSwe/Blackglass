# Third-party notices

- The VMD implementation follows the numerical conventions of vmdpy 0.2 (MIT). Its original notice is included in `strategy_nodes/VMDPY_LICENSE.txt`. [Primary paper](https://doi.org/10.1109/TSP.2013.2288675).
- The optional Hawkes reference follows the VolatilityHawkes example by neurotrader888. Its MIT notice is included in `strategy_nodes/VOLATILITY_HAWKES_LICENSE.txt`. [Pinned reference](https://github.com/neurotrader888/VolatilityHawkes/tree/51c8557eb078f1be368e1ff82c53c9118685e7de).
- Rust dependency versions are listed in the source `Cargo.lock` and the Windows package's `licenses/crates.txt`. Python dependencies are pinned separately. Upstream licenses apply to their respective dependencies.
- The Windows distribution bundles [Python Build Standalone](https://github.com/astral-sh/python-build-standalone) and the locked Python packages. CPython and package notices are included under `runtime/python/`.
- The Blackglass source distribution includes no third-party market archives, model weights, user runs, profiles, credentials, or logs. Synthetic data is generated locally. Bringing your own data or model does not grant redistribution rights.
