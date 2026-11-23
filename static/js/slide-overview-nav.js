// ─────────────────────────────────────────────────────────────────────
// Reveal-Overview: durch das Deck scrollen (Mausrad/Touchpad) und per Touch-Drag
// ziehen — statt „ein Slide pro Wisch“. Lesereihenfolge: Stapel von oben nach
// unten, danach der nächste Stapel; gibt es in y-Richtung keinen Nachbarn, geht
// es in x-Richtung weiter.
//   aicampusOverviewNav({ get, scoped })
//     get():  aktuelle Reveal-Instanz (oder null) — liest zur Ereigniszeit, überlebt Remounts
//     scoped: true → nur Ereignisse innerhalb des Reveal-Elements (eingebettete Vorschau);
//             false → überall außer auf Toolbar/Shortcuts-Panel (Präsentation)
// Genutzt von slides_present.html und slides_edit.html (Vorschau).
// ─────────────────────────────────────────────────────────────────────
function aicampusOverviewNav({ get, scoped = false }) {
  const ovr = (e) => {
    const r = get();
    if (!r || !r.isOverview()) return null;
    if (e && e.target && e.target.closest) {
      if (e.target.closest(".present-shortcuts, .present-toolbar")) return null;
      if (scoped && !r.getRevealElement().contains(e.target)) return null;
    }
    return r;
  };

  // Ein Schritt: axis "x" (links/rechts) oder "y" (oben/unten), dir = ±1
  function step(axis, dir) {
    const r = get();
    if (!r) return;
    const rt = r.availableRoutes();
    if (axis === "y" && (dir > 0 ? rt.down : rt.up)) return dir > 0 ? r.down() : r.up();
    if (dir > 0 ? !rt.right : !rt.left) return;
    if (axis === "x") return dir > 0 ? r.right() : r.left();
    // y ohne Nachbar: erstes Slide des nächsten Stapels bzw. letztes des vorherigen
    const i = r.getIndices().h + dir;
    const col = r.getHorizontalSlides()[i];
    r.slide(i, dir > 0 ? 0 : Math.max(0, col.querySelectorAll(":scope > section").length - 1));
  }
  const steps = (axis, n) => { for (let i = 0; i < Math.min(5, Math.abs(n)); i++) step(axis, Math.sign(n)); };

  // ── Mausrad / Touchpad ─────────────────────────────────────────────
  const WHEEL_STEP = 80;       // px Scrollweg je Slide (eine Mausrad-Raste ≈ 100)
  let acc = { x: 0, y: 0 }, lastWheel = 0;
  document.addEventListener("wheel", (e) => {
    if (e.ctrlKey || !ovr(e)) return;
    e.preventDefault();
    if (e.timeStamp - lastWheel > 250) acc = { x: 0, y: 0 };   // Pause → Rest verwerfen
    lastWheel = e.timeStamp;
    const k = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? 400 : 1;
    acc.x += e.deltaX * k;
    acc.y += e.deltaY * k;
    for (const ax of ["y", "x"]) {
      const n = Math.trunc(acc[ax] / WHEEL_STEP);
      if (n) { acc[ax] -= n * WHEEL_STEP; steps(ax, n); }
    }
  }, { passive: false });

  // ── Touch-Drag ─────────────────────────────────────────────────────
  // Abstand zweier Kacheln auf dem Bildschirm (Kachel + Rand) = Ziehweg je Slide
  function pitch(r) {
    const { h, v } = r.getIndices();
    const cur = r.getCurrentSlide().getBoundingClientRect();
    let w = cur.width * 1.1, ht = cur.height * 1.1;
    const hs = r.getHorizontalSlides(), nb = hs[h + 1] || hs[h - 1];
    if (nb) w = Math.abs(nb.getBoundingClientRect().left - hs[h].getBoundingClientRect().left) || w;
    const vs = [...hs[h].querySelectorAll(":scope > section")], nv = vs[v + 1] || vs[v - 1];
    if (nv) ht = Math.abs(nv.getBoundingClientRect().top - vs[v].getBoundingClientRect().top) || ht;
    return { w: Math.max(40, w), h: Math.max(40, ht) };
  }
  let t = null, noClick = false;
  document.addEventListener("touchstart", (e) => {
    t = null;
    const r = ovr(e);
    if (!r || e.touches.length !== 1) return;
    const p = e.touches[0];
    t = { x: p.clientX, y: p.clientY, nx: 0, ny: 0, drag: false, pitch: pitch(r) };
  }, { capture: true, passive: true });
  document.addEventListener("touchmove", (e) => {
    if (!t || !get() || !get().isOverview()) return;
    const p = e.touches[0], dx = p.clientX - t.x, dy = p.clientY - t.y;
    if (!t.drag && Math.hypot(dx, dy) < 12) return;
    t.drag = true;
    e.preventDefault();
    e.stopImmediatePropagation();     // Reveal's Ein-Slide-Swipe unterdrücken
    // Finger nach links/oben = vorwärts; Schritte gemäß Gesamt-Ziehweg seit Berührungsbeginn
    const nx = Math.trunc(-dx / t.pitch.w), ny = Math.trunc(-dy / t.pitch.h);
    if (ny !== t.ny) { steps("y", ny - t.ny); t.ny = ny; }
    if (nx !== t.nx) { steps("x", nx - t.nx); t.nx = nx; }
  }, { capture: true, passive: false });
  const endTouch = () => {
    if (t && t.drag) { noClick = true; setTimeout(() => { noClick = false; }, 400); }   // Drag ≠ Klick auf eine Kachel
    t = null;
  };
  document.addEventListener("touchend", endTouch, true);
  document.addEventListener("touchcancel", endTouch, true);
  document.addEventListener("click", (e) => { if (noClick) { e.stopPropagation(); e.preventDefault(); } }, true);
}
