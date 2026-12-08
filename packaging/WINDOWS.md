# Blackglass for Windows

Extract this ZIP on 64-bit Windows. Open the extracted folder and double-click **Open Blackglass.cmd**. The browser opens at `http://127.0.0.1:8765/`. The package includes the application, Python runtime, and dependencies for offline use.

Try **Graph Studio → Examples** to open a sample graph, **Markets** to browse the synthetic BTC/USDT, ETH/USDT and SOL/USDT tapes, or **Experiments** to try the included synthetic study.

Saved graphs, imported datasets, and runs are stored locally under `data/`. The included example data is generated for demonstration.

If port 8765 is already in use, open PowerShell in the extracted folder and run:

```powershell
& ".\Open Blackglass.cmd" -Port 8766
```

[Project and documentation](https://github.com/BlaaSwe/Blackglass)
