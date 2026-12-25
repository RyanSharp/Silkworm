// The sideways-scroll probe: injected by `bin/dashshots --overflow-probe` into a
// copy of the dashboard (never the real one), ahead of the page's own script.
// With ?ofprobe=1, once the view has drawn (every Details on Needs you
// opened), it measures what reaches past the screen's right edge -- each
// element and each run of text, not counting what sits in a box that scrolls
// or clips sideways itself -- and how far each scroller could move sideways,
// and writes that over the page. Mobile Safari's own layout, live data.
(function () {
  if (!/[?&]ofprobe=1/.test(location.search)) return;
  const name = (el) => el.tagName.toLowerCase() + (el.id ? "#" + el.id : "")
    + (typeof el.className === "string" && el.className.trim() ? "." + el.className.trim().split(/\s+/).join(".") : "");
  // The Needs-you box itself clips sideways only as a last guard: what it
  // would hide still counts, so the walk stops there.
  const tab = (p) => p.id === "inboxphone" || p.id === "inbox";
  const clipped = (n) => {
    for (let p = n.parentElement; p && p !== document.body && !tab(p); p = p.parentElement)
      if (getComputedStyle(p).overflowX !== "visible") return p;
    return null;
  };
  // With --overflow-long, tests/layout.py's long-token inbox, drawn by the
  // page's own functions in place of the live one (whose reads are stopped).
  const FIX = __OFFIX__;
  function draw() {
    if (!FIX) return;
    taskRead = () => new Promise(() => {});
    if (FIX.__plan) planView = FIX.__plan;
    if (FIX.__alerts) { alertList = FIX.__alerts; drawAlerts(); }
    inboxShowSnoozed = true;
    inboxData = FIX;
    drawInbox(FIX);
  }
  function run() {
    draw();
    for (const d of document.querySelectorAll("#inboxphone details.iraw, #inbox details.iraw")) d.open = true;
    const vw = document.documentElement.clientWidth, wide = [];
    for (const el of document.querySelectorAll("body *")) {
      if (el.id === "ofprobe" || !el.getClientRects().length) continue;
      const r = el.getBoundingClientRect(), c = clipped(el);
      if (r.right > vw + 0.5 && !(c && c.getBoundingClientRect().right <= vw + 0.5 && getComputedStyle(c).overflowX === "hidden"))
        wide.push(name(el) + " →" + Math.round(r.right) + (c ? " (in " + name(c) + ")" : ""));
    }
    const tw = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let t = tw.nextNode(); t; t = tw.nextNode()) {
      const el = t.parentElement;
      if (!el || !t.textContent.trim() || !el.getClientRects().length) continue;
      // Cut by a box that ends inside the screen (an ellipsis): not past it.
      let cut = false;
      for (let p = el; p && p !== document.body && !tab(p); p = p.parentElement)
        if (getComputedStyle(p).overflowX !== "visible" && p.getBoundingClientRect().right <= vw + 0.5) { cut = true; break; }
      if (cut) continue;
      const rg = document.createRange(); rg.selectNodeContents(t);
      if ([...rg.getClientRects()].some((r) => r.right > vw + 0.5))
        wide.push("text in " + name(el) + ": " + t.textContent.trim().slice(0, 30));
    }
    const sideways = [...document.querySelectorAll("body, html, body *")].filter((el) => {
      const o = getComputedStyle(el).overflowX;
      return (o === "auto" || o === "scroll" || el === document.documentElement || tab(el))
        && el.getClientRects().length && el.scrollWidth > el.clientWidth + 1;
    }).map((el) => name(el) + " " + el.scrollWidth + ">" + el.clientWidth);
    const d = document.createElement("div");
    d.id = "ofprobe";
    d.textContent = `viewport ${vw}px · ${wide.length} past the edge · ${sideways.length} scroll sideways\n`
      + sideways.slice(0, 6).join("\n") + (wide.length ? "\n" + wide.slice(0, 10).join("\n") : "");
    d.style.cssText = "position:fixed;left:8px;right:8px;bottom:120px;z-index:2147483647;white-space:pre-wrap;"
      + "background:" + (wide.length || sideways.length ? "#c0262d" : "#1d7a3a")
      + ";color:#fff;font:600 12px/1.35 -apple-system,sans-serif;padding:8px 10px;border-radius:10px;"
      + "pointer-events:none;overflow-wrap:anywhere";
    document.body.appendChild(d);
  }
  addEventListener("load", () => { if (FIX) setTimeout(draw, 1500); setTimeout(run, 6000); });
})();
