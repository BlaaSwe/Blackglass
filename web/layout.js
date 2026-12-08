"use strict";
(() => {
  function bindRail(button) {
    if (!button) return;
    const key = "btc-quant-lab.compact-rail";
    function update(on) {
      document.body.classList.toggle("rail-compact", on);
      const label = on ? "Expand navigation" : "Collapse navigation";
      button.setAttribute("aria-expanded", String(!on));
      button.title = label;
      button.setAttribute("aria-label", label);
    }
    try {
      update(localStorage.getItem(key) === "true");
    } catch {
      update(false);
    }
    button.onclick = () => {
      const on = !document.body.classList.contains("rail-compact");
      update(on);
      try {
        localStorage.setItem(key, String(on));
      } catch {}
    };
  }
  window.StudioLayout = { bindRail };
})();
