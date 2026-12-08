"use strict";
(() => {
  const columns = 12, unit = 40, gap = 4;
  const clamp = (n, low, high) => Math.min(high, Math.max(low, n));
  const integer = (n, fallback) => Number.isSafeInteger(n) ? n : fallback;
  const copy = (value) => JSON.parse(JSON.stringify(value));
  const uid = () => crypto.randomUUID();
  const order = (panes) => [...panes].sort((a, b) => a.y - b.y || a.x - b.x);
  const overlaps = (a, b) => a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y;
  const same = (a,b) => JSON.stringify(a)===JSON.stringify(b);
  const record = value => value && typeof value==="object" && !Array.isArray(value);

  function applyEdits(before, edited, latest) {
    const result={...latest};
    for (const key of new Set([...Object.keys(before),...Object.keys(edited)])) {
      if(same(before[key],edited[key])) continue;
      if(!Object.hasOwn(edited,key)) delete result[key];
      else if(record(before[key]) && record(edited[key]) && record(latest[key]))
        result[key]=applyEdits(before[key],edited[key],latest[key]);
      else result[key]=edited[key];
    }
    return result;
  }
  function mergeSpace(before,edited,latest,isSingle) {
    const result=applyEdits(before,edited,latest);
    result.panes=latest.panes.flatMap(remote=>{
      const base=before.panes.find(p=>p.id===remote.id);
      if(!base) return [remote];
      const local=edited.panes.find(p=>p.id===remote.id);
      return local ? [applyEdits(base,local,remote)] : [];
    });
    for(const p of edited.panes)
      if(!before.panes.some(b=>b.id===p.id) && !result.panes.some(b=>b.id===p.id || (isSingle(p.type) && b.type===p.type))) result.panes.push(p);
    // Independent edits may choose the same cells since the last paint.
    const placed=[];
    for(const p of order(result.panes)) {
      Object.assign(p,bounds(p));
      for(let hit; (hit=placed.find(q=>overlaps(p,q)));) p.y=hit.y+hit.h;
      placed.push(p);
    }
    return result;
  }

  function bounds(box) {
    const w = clamp(integer(box.w, 6), 1, columns);
    return { x: clamp(integer(box.x, 0), 0, columns-w), y: Math.max(0, integer(box.y, 0)),
      w, h: clamp(integer(box.h, 12), 2, 256) };
  }

  // Keep the requested position and every unaffected pane. An occupied destination can
  // swap into the vacated slot, otherwise it takes the next free rows in its column.
  function place(panes, pane, box) {
    const previous = {...pane};
    Object.assign(pane, bounds(box));
    const displaced = order(panes.filter(other => other !== pane && overlaps(other, pane)));
    const occupied = panes.filter(other => !displaced.includes(other));
    for (const other of displaced) {
      const swap = {...other, x: previous.x, y: previous.y};
      if (swap.x + swap.w <= columns && !occupied.some(p => overlaps(p, swap))) {
        Object.assign(other, {x: swap.x, y: swap.y});
      } else {
        for (;;) {
          const hits = occupied.filter(p => overlaps(p, other));
          if (!hits.length) break;
          other.y = Math.max(...hits.map(p => p.y+p.h));
        }
      }
      occupied.push(other);
    }
  }

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text) node.textContent = text;
    return node;
  }
  function button(text, label, action) {
    const b = el("button", "", text);
    b.type = "button";
    if (label) { b.title = label; b.setAttribute("aria-label", label); }
    if (action) b.onclick = action;
    return b;
  }

  function mount({kind, grid, host, button: suppliedButton, defaultName = "Default",
                  types, defaults, onChange, initialSplit = true, legacyTypes}) {
    const legacy = "btc-quant-lab.pane-grids.v1." + kind;
    const storage = "btc-quant-lab.pane-grids.v2." + kind + ".";
    const records = storage + "workspace.", tombstones = storage + "deleted.";
    const persisted = new Map();
    const pair = legacyTypes || defaults.slice(0, 2).map(p => p.type);
    const singletons = new Map(), views = new Map(), abort = new AbortController();
    const viewRoot = grid.closest(".view") || grid.parentElement;
    const storageRead = key => { try { return JSON.parse(localStorage.getItem(key)); } catch { return null; } };
    for (const [type, spec] of Object.entries(types)) {
      if (spec.getElement) singletons.set(type, spec.getElement());
    }
    const isSingle = type => singletons.has(type) || types[type].single === true;

    function newPane(type, geometry = {}) {
      return {id: uid(), type, ...bounds({w: types[type].width ?? 6, h: types[type].height ?? 12, ...geometry}),
        settings: {}};
    }
    function makeSpace(name, initial = []) {
      return {id: uid(), name, created: Date.now(), mode: "custom", panes: initial.map(p => newPane(p.type, p))};
    }
    function validSpace(space) {
      if (!space || typeof space.name !== "string" || !space.name.trim() ||
          typeof space.id !== "string" || !Array.isArray(space.panes)) return false;
      const ids = new Set(), singles = new Set();
      for (const p of space.panes) {
        if (!p || typeof p.id !== "string" || ids.has(p.id) || !Object.hasOwn(types, p.type) ||
            isSingle(p.type) && singles.has(p.type)) return false;
        ids.add(p.id); singles.add(p.type);
        if (!p.settings || typeof p.settings !== "object" || Array.isArray(p.settings)) p.settings = {};
        Object.assign(p, bounds(p));
      }
      return true;
    }
    function liveRecords() {
      try {
        return Object.keys(localStorage).filter(key => key.startsWith(records))
          .filter(key => !localStorage.getItem(tombstones+key.slice(records.length)))
          .map(storageRead).filter(validSpace)
          .sort((a,b) => a.created-b.created || a.id.localeCompare(b.id));
      } catch { return []; }
    }
    function previousChoice() {
      try { return sessionStorage.getItem(storage+"active") || localStorage.getItem(storage+"active"); }
      catch { return null; }
    }
    const durable = liveRecords(), initialized = !!storageRead(storage+"ready");
    let saved = durable.length ? {spaces:durable, active:previousChoice()} : initialized ? null : storageRead(legacy);
    if (!saved || !Array.isArray(saved.spaces) || !saved.spaces.length || !saved.spaces.every(validSpace)) saved = null;
    const spaces = saved?.spaces || [makeSpace(defaultName, defaults)];
    if (!saved) {
      spaces[0].default = true;
      // Two simultaneous first visits both initialize the same default workspace.
      if (!initialized) spaces[0].id = "00000000-0000-4000-8000-000000000001";
    }
    spaces.forEach((s,i) => { if (!Number.isFinite(s.created)) s.created=i; });
    for (const s of durable) persisted.set(s.id, JSON.stringify(s));
    let space = spaces.find(s => s.id === saved?.active) || spaces[0];
    if (!saved && pair.length > 1 && (kind === "studio" || kind === "workshop")) {
      const old = storageRead("btc-quant-lab." + kind + "-layout.v1");
      if (old && ["rows","columns","graph","chart"].includes(old.mode)) {
        const first = space.panes.find(p => p.type === pair[0]), second = space.panes.find(p => p.type === pair[1]);
        if (first && second) {
          const [a,b] = old.reverse ? [second,first] : [first,second];
          space.mode = old.mode;
          if (old.mode === "rows") {
            a.x = b.x = a.y = 0; a.w = b.w = columns;
            a.h = clamp(Math.round(((Number(old.height) || 450)+gap)/(unit+gap)), 2, 256); b.y = a.h;
          } else {
            const split = clamp(Math.round(columns*(Number(old.share) || 50)/100), 1, columns-1);
            a.x = a.y = b.y = 0; a.w = split; b.x = split; b.w = columns-split;
          }
          const placed = [a,b];
          for (const pane of space.panes.filter(p => p !== a && p !== b)) {
            if (placed.some(q => overlaps(pane,q))) Object.assign(pane,firstFree(pane.w,pane.h,placed));
            placed.push(pane);
          }
        }
      } else if (!initialSplit) space.mode = "graph";
    }

    grid.classList.add("pg-grid");
    host.classList.add("pg-tools");
    const park = el("div", "pg-park");
    park.hidden = true;
    grid.append(park);
    const select = el("select", "pg-select");
    select.setAttribute("aria-label", "Workspace");
    select.title = "Workspace";
    const add = button("+ Pane", "Add pane", () => toggleMenu("add"));
    const layout = suppliedButton || button("Layout");
    layout.type = "button"; layout.textContent = "Layout"; layout.title = "Workspace layout";
    layout.hidden = false; layout.removeAttribute("aria-pressed");
    layout.onclick = () => toggleMenu("layout");
    const menus = {add: el("div", "pg-menu"), layout: el("div", "pg-menu")};
    const toolbarPieces = [select];
    for (const [key, anchor] of [["add", add], ["layout", layout]]) {
      const box = el("div","pg-anchor"), menu = menus[key];
      menu.id = "pg-menu-" + uid();
      menu.hidden = true; menu.setAttribute("role","group");
      menu.setAttribute("aria-label", key === "add" ? "Pane types" : "Workspace layout");
      anchor.setAttribute("aria-controls",menu.id); anchor.setAttribute("aria-expanded","false");
      box.append(anchor,menu); toolbarPieces.push(box);
    }
    const status = el("span","pg-status");
    status.setAttribute("role","status");
    host.append(...toolbarPieces,status);
    const empty = el("div","pg-empty");
    const emptyAdd = button("Add pane", "", () => { add.focus(); toggleMenu("add"); });
    empty.append(emptyAdd); grid.append(empty);
    const toolbarPlace = document.createComment("workspace toolbar");
    host.before(toolbarPlace);
    const exit = button("Exit focus", "Exit workspace focus", () => focusWorkspace(false));
    exit.className = "pg-exit"; exit.hidden = true; viewRoot.prepend(exit);
    let menuOpen = null, modal = null, gesture = null, divider = null, focused = false, disposed = false;
    let maximized = null;

    function showMaximized(id) {
      maximized = views.has(id) ? id : null;
      grid.classList.toggle("pg-zoomed", maximized !== null);
      for (const [paneId, v] of views) {
        const zoomed = paneId === maximized;
        v.card.classList.toggle("pg-zoomed-pane", zoomed);
        const label = (zoomed ? "Restore " : "Maximize ") + v.name.textContent;
        v.expand.setAttribute("aria-label", label);
        v.expand.title = zoomed ? label + " (Esc)" : label;
      }
    }

    function announce(text) { status.textContent = text; }
    function persist(removed = []) {
      try {
        // A tab writes only its changed workspace records. Independent workspaces
        // never share a read-modify-write key, even if two tabs execute at once.
        for(const s of spaces) {
          const value=JSON.stringify(s);
          if(persisted.get(s.id)===value) continue;
          if(localStorage.getItem(tombstones+s.id)) { scheduleSync(); continue; }
          const key=records+s.id, before=persisted.get(s.id), latest=localStorage.getItem(key);
          if (before && latest && latest!==before) {
            const merged=mergeSpace(JSON.parse(before),s,JSON.parse(latest),isSingle);
            localStorage.setItem(key,JSON.stringify(merged));scheduleSync();
          } else localStorage.setItem(key,value);
          persisted.set(s.id,value);
        }
        for(const id of removed) {
          // A delayed writer may still hold this id. A tombstone wins over the
          // record until browser data is explicitly cleared.
          localStorage.setItem(tombstones+id,"1");
          localStorage.removeItem(records+id);persisted.delete(id);
        }
        sessionStorage.setItem(storage+"active",space.id);
        localStorage.setItem(storage+"active",space.id);
        localStorage.setItem(storage+"ready","1");
      }
      catch { announce("Browser storage unavailable. Layout retained for this session."); }
    }
    let syncTimer;
    function scheduleSync() {
      clearTimeout(syncTimer);
      syncTimer=setTimeout(syncPeers,0);
    }
    function syncPeers() {
      if(disposed) return;
      const current=liveRecords();
      if(!current.length) return;
      const prior=space;
      const changed = current.length!==spaces.length || current.some((s,i)=>
        s.id!==spaces[i]?.id || JSON.stringify(s)!==persisted.get(s.id));
      if(!changed) return;
      // Preserve the objects captured by active chart/controller event handlers.
      const next=current.map(incoming=>{
        const existing=spaces.find(s=>s.id===incoming.id), encoded=JSON.stringify(incoming);
        if(!existing || encoded===persisted.get(incoming.id)) {
          persisted.set(incoming.id,encoded);return existing || incoming;
        }
        const panes=incoming.panes.map(row=>{
          const pane=existing.panes.find(p=>p.id===row.id && p.type===row.type);
          if(!pane) return row;
          if(JSON.stringify(row.settings)!==JSON.stringify(pane.settings)) {
            const v=views.get(pane.id);
            if(v && !singletons.has(v.type)) { release(v);views.delete(pane.id); }
          }
          for(const k of Object.keys(pane)) if(!Object.hasOwn(row,k)) delete pane[k];
          return Object.assign(pane,row);
        });
        for(const k of Object.keys(existing)) if(!Object.hasOwn(incoming,k)) delete existing[k];
        Object.assign(existing,incoming,{panes});
        persisted.set(incoming.id,encoded);return existing;
      });
      spaces.splice(0,spaces.length,...next);
      for(const id of persisted.keys()) if(!spaces.some(s=>s.id===id)) persisted.delete(id);
      space=spaces.find(s=>s.id===prior.id) || spaces.find(s=>s.default) || spaces[0];
      if(space!==prior) { leave();announce("The workspace was deleted in another tab."); }
      else if(modal?.dataset.paneId && !space.panes.some(p=>p.id===modal.dataset.paneId)) {
        modal.close();announce("The pane was removed in another tab.");
      }
      gesture?.();
      render();
    }
    window.addEventListener("storage",e=>{
      if(!e.key || e.key.startsWith(records) || e.key.startsWith(tombstones)) scheduleSync();
    },{signal:abort.signal});
    function visiblePanes() {
      const solo = space.mode === "graph" ? pair[0] : space.mode === "chart" ? pair[1] : null;
      return order(solo ? space.panes.filter(p => p.type === solo) : space.panes);
    }
    const paneFor = type => visiblePanes().find(p => p.type===type);
    function savePaneSettings(pane, patch) { Object.assign(pane.settings, copy(patch));persist(); }
    function active() { return {kind,id:space.id,name:space.name,panes:visiblePanes().map(p=>({...p}))}; }

    function closeMenus() {
      menuOpen = null;
      for (const key of ["add","layout"]) {
        menus[key].hidden = true; (key === "add" ? add : layout).setAttribute("aria-expanded","false");
      }
    }
    function toggleMenu(key) {
      const show = menuOpen !== key;
      closeMenus(); if (!show) return;
      const menu = menus[key];
      menu.replaceChildren();
      function item(text, action, options = {}) {
        const b = button(text, "", () => { closeMenus(); action(); });
        b.disabled = Boolean(options.disabled);
        if (options.pressed !== undefined) b.setAttribute("aria-pressed", String(options.pressed));
        menu.append(b);
      }
      if (key === "add") {
        for (const [type, spec] of Object.entries(types)) {
          item(spec.label, () => reveal(type), {disabled:isSingle(type) && visiblePanes().some(p=>p.type===type)});
        }
      } else {
        item("New workspace", () => workspaceDialog("new"));
        item("Duplicate workspace", () => workspaceDialog("duplicate"));
        item("Rename workspace", () => workspaceDialog("rename"));
        item("Delete workspace", () => workspaceDialog("delete"));
        menu.append(el("hr"));
        item("Side by side", () => arrange("columns"), {pressed:space.mode==="columns"});
        item("Stacked", () => arrange("rows"), {pressed:space.mode==="rows"});
        if (pair[1]) {
          const names = kind==="workshop" ? ["Definition only","Chart only"] :
            kind==="studio" ? ["Graph only","Chart only"] : pair.map(t=>types[t].label+" only");
          item(names[0], () => arrange("graph"), {pressed:space.mode==="graph"});
          item(names[1], () => arrange("chart"), {pressed:space.mode==="chart"});
        }
        item("Swap panes", () => reorder(visiblePanes()[1], -1), {disabled:visiblePanes().length < 2});
        item("Reset pane sizes", () => arrange("default"));
        item("Stack on narrow screens", () => { space.stackNarrow=space.stackNarrow===false;commit();layout.focus(); },
          {pressed:space.stackNarrow!==false});
        item("Focus workspace", () => focusWorkspace(true));
      }
      menuOpen = key; menu.hidden = false;
      const anchor = key === "add" ? add : layout;
      anchor.setAttribute("aria-expanded","true");
      // A toolbar can wrap onto the first column on small screens.
      menu.style.left = ""; menu.style.right = "";
      const rect = menu.getBoundingClientRect();
      if (rect.left < 4) { menu.style.right = "auto"; menu.style.left = "0"; }
      menu.querySelector("button:not(:disabled)")?.focus();
    }
    document.addEventListener("pointerdown", e => { if (!host.contains(e.target)) closeMenus(); }, {signal:abort.signal});
    document.addEventListener("keydown", e => {
      if (e.key === "Escape" && menuOpen) {
        const anchor = menuOpen==="add" ? add : layout; closeMenus(); anchor.focus();
      } else if (e.key === "Escape" && maximized && !modal && !e.defaultPrevented && !e.target.closest?.(".qa-axes")) {
        const opener = views.get(maximized)?.expand;
        showMaximized(null);
        opener?.focus({preventScroll:true});
      } else if (e.key === "Escape" && focused && !modal) focusWorkspace(false);
      if (e.key==="Tab" && focused && !modal) {
        const nodes=[...viewRoot.querySelectorAll("button,input,textarea,select,summary,[tabindex='0']")].filter(
          node=>!node.disabled && node.getClientRects().length);
        if(e.shiftKey && document.activeElement===nodes[0]) { e.preventDefault(); nodes.at(-1)?.focus(); }
        if(!e.shiftKey && document.activeElement===nodes.at(-1)) { e.preventDefault(); nodes[0]?.focus(); }
      }
    }, {signal:abort.signal});
    function focusWorkspace(on) {
      focused = on;
      if(on && !viewRoot.contains(host)) exit.after(host);
      if(!on && host.previousSibling!==toolbarPlace) toolbarPlace.after(host);
      viewRoot.classList.toggle("ql-focus",on); document.body.classList.toggle("ql-focus-open",on);
      exit.hidden = !on;
      (on ? exit : layout).focus();
    }

    function dialog(title, opener) {
      const d = el("dialog","pg-dialog"), form = el("form"), heading = el("h2","",title);
      heading.id = "pg-title-"+uid(); d.setAttribute("aria-labelledby",heading.id);
      const fields = el("div", "pg-fields"), actions = el("div", "pg-actions");
      const cancel = button("Cancel", "", () => d.close());
      actions.append(cancel); form.append(heading,fields,actions); d.append(form);
      viewRoot.append(d); modal = d;
      d.addEventListener("close",()=>{ if (modal===d) modal=null; d.remove(); if (opener?.isConnected) opener.focus(); }, {once:true});
      return {d,form,fields,actions};
    }
    function workspaceDialog(action) {
      const titles = {new:"New workspace",duplicate:"Duplicate workspace",rename:"Rename workspace",delete:"Delete workspace"};
      const {d,form,fields,actions} = dialog(titles[action], select);
      const input = el("input");
      if (action==="delete") {
        fields.append(el("p","","Delete “"+space.name+"” and its pane layout?"));
      } else {
        const label = el("label","","Workspace name");
        input.required=true; input.maxLength=80;
        input.value = action==="new" ? "Workspace "+(spaces.length+1) : action==="duplicate" ? space.name+" copy" : space.name;
        label.append(input); fields.append(label);
      }
      const submit = button(({new:"Create",duplicate:"Duplicate",rename:"Save",delete:"Delete"})[action]);
      submit.type = "submit"; actions.append(submit);
      form.onsubmit = e => {
        e.preventDefault(); const name=input.value.trim();
        if (action!=="delete" && !name) { input.focus(); return; }
        const removed=[];
        if (action==="rename") space.name=name;
        else if (action==="delete") {
          const index=spaces.indexOf(space);removed.push(space.id);spaces.splice(index,1);
          if (!spaces.length) spaces.push({...makeSpace(defaultName), default:true});
          else if(space.default) spaces[0].default=true;
          space=spaces[Math.min(index,spaces.length-1)];
        } else {
          const next=makeSpace(name);
          if (action==="duplicate") {
            next.mode=space.mode;
            if(space.stackNarrow===false) next.stackNarrow=false;
            next.panes=copy(space.panes).map(p=>({...p,id:uid()}));
          }
          spaces.push(next); space=next;
        }
        d.close(); commit(removed);
      };
      d.showModal(); if(action!=="delete") {input.focus();input.select();}
    }

    function firstFree(w,h, panes) {
      const bottom = panes.reduce((n,p)=>Math.max(n,p.y+p.h),0);
      for(let y=0;y<=bottom;y++) for(let x=0;x<=columns-w;x++) {
        const box={x,y,w,h}; if(!panes.some(p=>overlaps(p,box))) return box;
      }
    }
    function appendPane(type) {
      const p=newPane(type);
      Object.assign(p, firstFree(p.w,p.h,space.panes));
      space.panes.push(p); return p;
    }
    function reveal(type) {
      if (!Object.hasOwn(types,type)) return;
      if (maximized) showMaximized(null);
      let p = isSingle(type) && space.panes.find(p=>p.type===type);
      if (!p) { space.mode="custom"; p=appendPane(type); }
      if (!visiblePanes().includes(p)) space.mode="custom";
      commit(); const v=views.get(p.id);
      v?.move.focus({preventScroll:true}); v?.card.scrollIntoView({block:"nearest"});
      return p.id;
    }

    function arrange(mode) {
      if (maximized) showMaximized(null);
      space.mode=mode;
      if (mode==="chart" || mode==="graph") {
        const type=pair[mode==="chart"?1:0];
        if (type && !space.panes.some(p=>p.type===type)) appendPane(type);
      } else {
        const all=order(space.panes);
        if (mode==="rows") {
          let y=0; for (const p of all) { p.x=0; p.y=y; p.w=columns; y+=p.h; }
        } else if (mode==="columns") {
          let y=0;
          for(let i=0;i<all.length;i+=2) {
            const a=all[i], b=all[i+1]; a.x=0; a.y=y; a.w=b?6:12;
            if (b) { b.x=6; b.y=y; b.w=6; }
            y+=Math.max(a.h,b?.h || 0);
          }
        } else {
          const placed=[];
          for (const p of all) {
            const original=defaults.find(d=>d.type===p.type);
            const size=bounds(original || {w:types[p.type].width ?? 6, h:types[p.type].height ?? 12});
            const fits=original&&!placed.some(q=>overlaps(size,q));
            Object.assign(p,fits?size:firstFree(size.w,size.h,placed)); placed.push(p);
          }
          space.mode="custom";
        }
      }
      commit(); layout.focus();
    }
    function reorder(p,direction) {
      const sorted=order(space.panes), i=sorted.indexOf(p), next=i+direction;
      if(i<0 || next<0 || next>=sorted.length) return;
      const other=sorted[next], equal=p.w===other.w && p.h===other.h;
      if(equal) {
        const x=p.x, y=p.y; p.x=other.x;p.y=other.y;other.x=x;other.y=y;
      } else {
        sorted.splice(i,1);sorted.splice(next,0,p);
        let x=0,y=0,height=0;
        for(const box of sorted) {
          if(x && x+box.w>columns) { x=0;y+=height;height=0; }
          box.x=x;box.y=y; x+=box.w; height=Math.max(height,box.h);
        }
      }
      space.mode="custom"; commit(); views.get(p.id)?.move.focus();
    }

    function paneName(p) { return p.name || types[p.type].label; }
    function configure(p, opener) {
      const {d,form,fields,actions}=dialog("Configure "+paneName(p),opener);
      d.dataset.paneId=p.id;
      const original={...p};
      const titleField=el("label","pg-title-field","Pane name"), titleInput=el("input");
      titleInput.maxLength=80;titleInput.placeholder=types[p.type].label;titleInput.value=p.name || "";
      titleField.append(titleInput);fields.append(titleField);
      const inputs={};
      for (const [key,label,max,origin] of [["x","Column",12,1],["y","Row",1000000,1],["w","Width (columns)",12,0],["h","Height (rows)",256,0]]) {
        const field=el("label","",label), input=el("input");
        input.type="number"; input.step="1"; input.min=key==="h"?"2":"1"; input.max=String(max);
        input.required=true; input.value=p[key]+origin;field.append(input);fields.append(field); inputs[key]=input;
      }
      const chooser=el("div","pg-order");
      const all=order(space.panes),i=all.indexOf(p);
      const copyType=types[p.type].duplicateAs || p.type;
      if(Object.hasOwn(types,copyType) && !isSingle(copyType)) {
        chooser.append(button("Duplicate pane","",()=>{
          const next=newPane(copyType,{w:p.w,h:p.h});
          Object.assign(next,firstFree(next.w,next.h,space.panes));
          if (p.name) next.name=p.name;
          next.settings=copy(p.settings);space.panes.push(next);space.mode="custom";
          d.close();commit();views.get(next.id)?.move.focus();
        }));
      }
      for(const [text,dir] of [["Move earlier",-1],["Move later",1]]) {
        const b=button(text,"",()=>{ d.close();reorder(p,dir); });
        b.disabled=i+dir<0 || i+dir>=all.length; chooser.append(b);
      }
      fields.append(chooser);
      const remove=button("Remove pane","",()=>{ d.close();
        const index=space.panes.indexOf(p);if(index<0)return;space.panes.splice(index,1);
        space.mode="custom";commit();add.focus(); });
      actions.prepend(remove); const save=button("Apply"); save.type="submit";actions.append(save);
      form.onsubmit=e=>{ e.preventDefault();
        if(!space.panes.includes(p)) {d.close();return;}
        const box={x:+inputs.x.value-1,y:+inputs.y.value-1,w:+inputs.w.value,h:+inputs.h.value};
        for(const k of Object.keys(box)) if(box[k]===original[k]) box[k]=p[k];
        if(box.x+box.w>columns) {
          inputs.w.setCustomValidity("Width extends beyond column 12.");inputs.w.reportValidity();
          inputs.w.setCustomValidity("");return;
        }
        const title=titleInput.value.trim();
        if(title!==(original.name || "")) {
          if(title) p.name=title; else delete p.name;
        }
        d.close();
        if(Object.keys(box).some(k=>box[k]!==p[k])) { space.mode="custom";place(space.panes,p,box); }
        commit();
      }; d.showModal(); titleInput.focus(); titleInput.select();
    }

    function geometry(p) {
      return space.mode==="chart" || space.mode==="graph" ? {...p,x:0,y:0,w:columns} : p;
    }
    function styleBox(node, p) {
      node.style.setProperty("--pg-x",String(p.x+1)); node.style.setProperty("--pg-y",String(p.y+1));
      node.style.setProperty("--pg-w",String(p.w)); node.style.setProperty("--pg-h",String(p.h));
    }
    function adjust(p, box) { space.mode="custom";place(space.panes,p,box);commit(); }

    function handle(node, p, resize) {
      const dirs={ArrowLeft:[-1,0],ArrowRight:[1,0],ArrowUp:[0,-1],ArrowDown:[0,1]};
      node.onkeydown=e=>{
        if(!Object.hasOwn(dirs,e.key)) return; e.preventDefault();
        const [dx,dy]=dirs[e.key], n=e.shiftKey?3:1;
        if(!resize && grid.dataset.narrow==="true" && dy) reorder(p,dy);
        else if(resize) adjust(p,{...p,w:clamp(p.w+dx*n,1,columns-p.x),h:p.h+dy*n});
        else adjust(p,{...p,x:p.x+dx*n,y:p.y+dy*n});
        node.focus({preventScroll:true});
      };
      node.onpointerdown=e=>{
        if(e.button!==0 || gesture) return;
        e.preventDefault();node.focus({preventScroll:true});node.setPointerCapture(e.pointerId);
        const box=grid.getBoundingClientRect(), narrow=grid.dataset.narrow==="true", old={...geometry(p)};
        const gx=(box.width+gap)/columns, gy=unit+gap;
        const ghost=el("div","pg-ghost");ghost.setAttribute("aria-hidden","true");grid.append(ghost);
        grid.classList.add("pg-dragging"); const card=views.get(p.id).card;
        card.classList.add("pg-held"); let target=null, next=old, moved=false;
        function paintGhost() {
          if(!narrow) {
            ghost.style.cssText="left:"+next.x*gx+"px;top:"+next.y*gy+"px;width:"+(next.w*gx-gap)+"px;height:"+(next.h*gy-gap)+"px";
          } else {
            const dest=target?views.get(target.id).card:card, rect=dest.getBoundingClientRect();
            const top=rect.top-grid.getBoundingClientRect().top;
            ghost.style.cssText="left:0;top:"+top+"px;width:100%;height:"+(resize?next.h*gy-gap:rect.height)+"px";
          }
        }
        paintGhost();
        const scrollStart=window.scrollY;
        function move(ev) {
          if(ev.pointerId!==e.pointerId) return;
          const dx=Math.round((ev.clientX-e.clientX)/gx);
          const dy=Math.round((ev.clientY-e.clientY+window.scrollY-scrollStart)/gy);
          if(Math.abs(ev.clientX-e.clientX)>4 || Math.abs(ev.clientY-e.clientY)>4) moved=true;
          if(resize) next=bounds({...old,w:narrow?old.w:clamp(old.w+dx,1,columns-old.x),h:old.h+dy});
          else if(narrow) {
            const sorted=visiblePanes();
            target=sorted.find(q=>{const r=views.get(q.id).card.getBoundingClientRect();return ev.clientY<=r.bottom;}) || sorted.at(-1);
          } else next=bounds({...old,x:old.x+dx,y:old.y+dy});
          paintGhost();
        }
        function end(ev) {
          if(ev && ev.pointerId!==e.pointerId) return;
          node.removeEventListener("pointermove",move);node.removeEventListener("pointerup",end);
          node.removeEventListener("pointercancel",cancel);node.removeEventListener("lostpointercapture",cancel);
          gesture=null;card.classList.remove("pg-held");ghost.remove();grid.classList.remove("pg-dragging");
          if(node.hasPointerCapture(e.pointerId)) node.releasePointerCapture(e.pointerId);
          if(!moved || !ev || ev.type!=="pointerup") return;
          if(narrow && !resize) {
            if(target && target!==p) { const all=order(space.panes);reorder(p,all.indexOf(target)-all.indexOf(p)); }
          } else adjust(p,next);
        }
        function cancel(){end(null);}
        gesture=cancel;
        node.addEventListener("pointermove",move);node.addEventListener("pointerup",end);
        node.addEventListener("pointercancel",cancel);node.addEventListener("lostpointercapture",cancel);
      };
    }

    function createView(p) {
      const spec=types[p.type], card=el("div","pg-pane"), head=el("div","pg-head"), body=el("div","pg-body");
      card.dataset.paneType=p.type;card.dataset.paneId=p.id;
      const move=button("⠿", "Move "+spec.label), name=el("span","pg-label",spec.label);
      move.className="pg-move"; move.title="Move "+spec.label+" · drag or arrow keys";
      const settings=button("⋯","Configure "+spec.label);settings.onclick=()=>configure(p,settings);
      const expand=button("", "Maximize "+spec.label, () => showMaximized(maximized === p.id ? null : p.id));
      expand.className="pg-expand";
      const resize=button("◢","Resize "+spec.label);resize.className="pg-resize";
      resize.title="Resize "+spec.label+" · drag or arrow keys";
      head.append(move,name,expand,settings);card.append(head,body,resize);grid.append(card);
      handle(move,p,false);handle(resize,p,true);
      let cleanup;
      if(singletons.has(p.type)) {
        const source=singletons.get(p.type);source.hidden=false;body.append(source);
      } else {
        const controller=spec.create(body,{id:p.id,workspaceId:space.id,settings:p.settings,
          saveSettings:patch=>savePaneSettings(p,patch)});
        cleanup=typeof controller==="function" ? controller : ()=>controller?.destroy?.();
      }
      return {card,body,move,name,expand,settings,resize,cleanup,type:p.type};
    }
    function release(v) {
      if(singletons.has(v.type)) park.append(singletons.get(v.type));
      v.cleanup?.();v.card.remove();
    }
    function buildDivider(panes) {
      divider?.remove();divider=null;
      if(panes.length<2 || !["rows","columns"].includes(space.mode)) return;
      const vertical=space.mode==="rows" || grid.dataset.narrow==="true", p=panes[0], second=panes[1];
      const div=el("div","pg-divider");divider=div;
      div.dataset.axis=vertical?"y":"x";div.tabIndex=0;
      div.setAttribute("role","separator");div.setAttribute("aria-label","Resize workspace panes");
      div.setAttribute("aria-orientation",vertical?"horizontal":"vertical");
      div.setAttribute("aria-valuenow",vertical?p.h*(unit+gap)-gap:p.w);
      div.setAttribute("aria-valuemin",vertical?2*(unit+gap)-gap:1);div.setAttribute("aria-valuemax",vertical?256*(unit+gap)-gap:11);
      function set(n) {
        if(vertical) {
          const h=clamp(n,2,256),delta=h-p.h; p.h=h;
          if(space.mode==="rows") for(const q of panes.slice(1)) q.y+=delta;
        } else {p.w=clamp(n,1,11);second.x=p.w;second.w=12-p.w;}
        commit(); divider?.focus({preventScroll:true});
      }
      div.onkeydown=e=>{
        const dir=vertical ? {ArrowDown:1,ArrowUp:-1} : {ArrowRight:1,ArrowLeft:-1};
        if(dir[e.key]) { e.preventDefault();set((vertical?p.h:p.w)+dir[e.key]*(e.shiftKey?3:1)); }
      };
      div.onpointerdown=e=>{
        if(e.button!==0) return;e.preventDefault();div.setPointerCapture(e.pointerId);
        const start=vertical?e.clientY:e.clientX, initial=vertical?p.h:p.w;
        div.onpointerup=ev=>{ if(ev.pointerId!==e.pointerId) return;
          set(initial+Math.round(((vertical?ev.clientY:ev.clientX)-start)/(vertical?unit+gap:(grid.clientWidth+gap)/columns)));
        };
      };
      views.get(p.id).card.append(div);
    }
    function render() {
      grid.dataset.narrow=String(grid.clientWidth>0 && grid.clientWidth<620 && space.stackNarrow!==false);
      const panes=visiblePanes(),ids=new Set(panes.map(p=>p.id));
      for(const [id,v] of views) if(!ids.has(id)){ release(v);views.delete(id); }
      // A singleton that has never been displayed must not leak into a new empty workspace.
      for(const [type,node] of singletons) if(!panes.some(p=>p.type===type) && node.parentElement!==park) park.append(node);
      for(const p of panes) {
        if(!views.has(p.id)) views.set(p.id,createView(p));
        const v=views.get(p.id), title=paneName(p);
        v.name.textContent=title;v.name.title=types[p.type].label;
        for(const [command,node] of [["Move",v.move],["Resize",v.resize],["Configure",v.settings]]) {
          node.setAttribute("aria-label",command+" "+title);
          node.title=command+" "+title+(node===v.settings?"":" · drag or arrow keys");
        }
        styleBox(v.card,geometry(p));
      }
      let previous=park;
      for(const p of panes) {
        const card=views.get(p.id).card;
        if(previous.nextElementSibling!==card) previous.after(card);
        previous=card;
      }
      empty.hidden=panes.length>0;
      showMaximized(maximized);
      select.replaceChildren(...spaces.map(s=>new Option(s.name,s.id)));select.value=space.id;
      grid.dataset.workspace=space.id;
      buildDivider(panes);onChange?.(active());
    }
    function commit(removed) { persist(removed);render(); }
    function choose(id) {
      const chosen=spaces.find(s=>s.id===id);
      if(!chosen) return false;
      if(chosen!==space) { closeMenus();space=chosen;commit(); }
      return true;
    }
    select.onchange=()=>choose(select.value);
    const observer=new ResizeObserver(([entry])=>{
      const w=entry.contentRect.width;
      if(!w) return;
      const narrow=String(w<620 && space.stackNarrow!==false);
      if(narrow!==grid.dataset.narrow){grid.dataset.narrow=narrow;buildDivider(visiblePanes());}
    });
    grid.dataset.narrow=String(grid.clientWidth>0 && grid.clientWidth<620);
    observer.observe(grid);persist();render();
    function leave(){ closeMenus();gesture?.();if(modal?.open)modal.close();if(maximized)showMaximized(null);if(focused)focusWorkspace(false); }
    function list() {
      const base=spaces.find(s=>s.default) || spaces[0];
      return spaces.map(s=>({id:s.id,name:s.name,default:s===base}));
    }
    return {leave,active,reveal,list,
      select:choose,has:type=>Boolean(paneFor(type)),settings:type=>paneFor(type)?.settings ?? null,
      saveSettings(type,patch){const pane=paneFor(type); if(pane)savePaneSettings(pane,patch);},
      refresh(){if(!disposed)render();},
      destroy(){
        if(disposed)return;disposed=true;leave();abort.abort();observer.disconnect();clearTimeout(syncTimer);
        for(const v of views.values())release(v);views.clear();grid.append(...singletons.values());
        for(const node of [park,empty,exit,status,toolbarPlace,...toolbarPieces])node.remove();
        grid.classList.remove("pg-grid");host.classList.remove("pg-tools");
      }};
  }
  window.PaneGrid = {mount};
})();
