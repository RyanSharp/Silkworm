// The app shell's probe: injected by `bin/dashshots --shell-probe` into a copy
// of the dashboard (never the real one), ahead of the page's own script. With
// ?shprobe=top or ?shprobe=bottom, once the view has drawn it takes each
// scroller on screen to that end, then pushes the page itself as far as it
// will go -- what a fling past the scroller's end hands on to the document --
// and writes over the page what that did: how far the document could move,
// how far it did, and each one's overscroll-behavior. A page that moves shows
// it in the photograph (blank space where the app was), and the label says why.
// The simulator has no touch automation, so a real fling, and iOS's
// rubber-band, can't be made here: the label's overscroll-behavior is what
// stops that, the move is what shows the document is scrollable at all.
(function () {
  const q = new URLSearchParams(location.search);
  const end = q.get("shprobe");
  if (end !== "top" && end !== "bottom") return;
  const cs = (el) => getComputedStyle(el);
  const name = (el) => el.id ? "#" + el.id
    : el.tagName.toLowerCase() + (el.parentElement && el.parentElement.id ? " in #" + el.parentElement.id : "");
  // The outermost ones: a scroller inside another (a code block in the chat)
  // hands its overscroll to that one, which is what must stop it.
  function scrollers() {
    const all = Array.from(document.querySelectorAll("body *")).filter((el) => {
      if (!/auto|scroll/.test(cs(el).overflowY) || !el.getClientRects().length) return false;
      const r = el.getBoundingClientRect();
      return r.height > 100 && r.width > Math.min(innerWidth * 0.6, 300) && cs(el).visibility !== "hidden";
    });
    return all.filter((el) => !all.some((o) => o !== el && o.contains(el)));
  }
  function run() {
    const list = scrollers();
    for (const el of list) el.scrollTop = end === "top" ? 0 : el.scrollHeight;
    const se = document.scrollingElement || document.documentElement;
    const room = se.scrollHeight - se.clientHeight;
    window.scrollTo(0, 100000);
    se.scrollTop = 100000;
    // iOS answers a scroll past the end at once with the asked-for offset and
    // clamps it a moment later: read where the page settled.
    setTimeout(() => report(list, room), 1500);
  }
  function report(list, room) {
    const se = document.scrollingElement || document.documentElement;
    // How far the page moved: the window's own offset, and where the app's
    // first box now is on screen (0 unless the document slid under it).
    const parts = {scrollY: Math.round(window.scrollY), scrollTop: Math.round(se.scrollTop),
                   bodyTop: Math.round(-document.body.getBoundingClientRect().top)};
    const moved = Math.max(parts.scrollY, parts.scrollTop, parts.bodyTop);
    const rootOB = cs(document.documentElement).overscrollBehaviorY;
    const bodyOB = cs(document.body).overscrollBehaviorY;
    const inner = list.map((el) => ({el: name(el), ob: cs(el).overscrollBehaviorY,
                                     fits: el.scrollHeight <= el.clientHeight}));
    const ok = room <= 0 && moved === 0 && rootOB === "none" && bodyOB === "none" && inner.length > 0
      && inner.every((s) => s.ob === "contain" || s.ob === "none");
    const box = document.createElement("div");
    box.style.cssText = "position:fixed;left:8px;right:8px;top:45%;z-index:2147483647;padding:10px 12px;"
      + "border-radius:10px;font:600 13px/1.35 -apple-system,sans-serif;color:#fff;white-space:pre-wrap;"
      + "background:" + (ok ? "rgba(20,120,60,.92)" : "rgba(170,30,30,.92)");
    box.textContent = (ok ? "PASS" : "FAIL") + "  shell probe, scroller at " + end + "\n"
      + "page could scroll " + room + "px, moved " + moved + "px " + JSON.stringify(parts) + "\n"
      + "html " + rootOB + ", body " + bodyOB + "\n"
      + (inner.length ? inner.map((s) => s.el + ": " + s.ob + (s.fits ? " (fits)" : "")).join("\n")
                      : "no scroller on screen: " + Array.from(document.querySelectorAll("body *"))
                        .filter((el) => /auto|scroll/.test(cs(el).overflowY) && el.getClientRects().length)
                        .map((el) => name(el) + " " + Math.round(el.getBoundingClientRect().height) + "h")
                        .slice(0, 6).join(", "));
    document.body.appendChild(box);
  }
  addEventListener("load", () => setTimeout(run, 5500));
})();
