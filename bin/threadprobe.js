// The dashboard's thread-open probe: injected by `bin/dashshots --thread-perf
// KEY` into a copy of the dashboard (never the real one), ahead of the page's
// own script. With ?tperf=<thread key> it opens that thread as a tap would
// (openSession, once the list has it) and reports, as JSON lines to the
// harness (the stand-in bot, __BOT__):
//   first_paint_ms   from the tap to the frame after the thread's first
//                    message was drawn (what the owner sees first)
//   done_ms          from the tap to the read being drawn whole
//   fetch            the /api/session read: its time, and its size on the
//                    wire and unpacked (the browser's resource timing)
//   dom              elements under the messages, messages drawn, images and
//                    videos (and of those, how many have started loading)
//   earlier          scrolled to the top: what "load earlier" brought, if the
//                    page has it (the messages drawn before and after, and
//                    how long it took)
(function () {
  const m = /[?&]tperf=([^&]+)/.exec(location.search);
  if (!m) return;
  const KEY = decodeURIComponent(m[1]);
  const BOT = "__BOT__";
  const log = e => fetch(BOT + "/probe/log", {method: "POST", mode: "no-cors", body: JSON.stringify(e)})
    .catch(() => {});
  const sleep = ms => new Promise(ok => setTimeout(ok, ms));
  const frame = () => new Promise(ok => requestAnimationFrame(() => ok(performance.now())));
  const msgsEl = () => document.getElementById("tmsgs");
  const drawn = () => (msgsEl() ? msgsEl().querySelectorAll(".citem").length : 0);
  function dom() {
    const el = msgsEl();
    if (!el) return null;
    const imgs = [...el.querySelectorAll("img")], vids = [...el.querySelectorAll("video")];
    return {elements: el.getElementsByTagName("*").length, items: drawn(),
            images: imgs.length, images_loading: imgs.filter(i => i.complete || i.currentSrc).length,
            videos: vids.length};
  }
  function fetches(since) {
    return (performance.getEntriesByType ? performance.getEntriesByType("resource") : [])
      .filter(e => e.startTime >= since && /\/api\/session\?/.test(e.name))
      .map(e => ({ms: +e.duration.toFixed(1), ttfb_ms: +(e.responseStart - e.startTime).toFixed(1),
                  wire_bytes: e.transferSize || e.encodedBodySize || 0,
                  bytes: e.decodedBodySize || 0, url: e.name.replace(/^.*\/api\/session\?/, "")}));
  }
  async function run() {
    for (let i = 0; i < 200 && !(typeof lastSessions !== "undefined" &&
                                  (lastSessions || []).some(s => s.key === KEY)); i++) await sleep(100);
    await sleep(1500);                         // the list settled, nothing else in flight
    const t0 = performance.now();
    openSession(KEY);
    let first = null;
    while (performance.now() - t0 < 60000) {
      const t = await frame();
      if (first === null && drawn() > 0) first = await frame();   // the frame after: painted
      if (typeof tview !== "undefined" && tview.key === KEY && tview.cursor > 0 && !tview.busy && first !== null) break;
    }
    const done = performance.now();
    await sleep(300);
    const out = {phase: "tperf", width: innerWidth, key: KEY,
                 first_paint_ms: first === null ? null : +(first - t0).toFixed(1),
                 done_ms: +(done - t0).toFixed(1), fetch: fetches(t0), dom: dom(),
                 total_messages: typeof tview !== "undefined" ? (tview.total || (tview.msgs || []).length) : null};
    // Scrolled to the top: earlier history, when the page pages it.
    const scroller = document.querySelector("main");
    if (scroller) {
      const before = drawn(), t1 = performance.now();
      scroller.scrollTop = 0;
      scroller.dispatchEvent(new Event("scroll"));
      let after = before;
      while (performance.now() - t1 < 8000) {
        await frame();
        after = drawn();
        if (after > before && !(typeof tview !== "undefined" && tview.earlierBusy)) break;
      }
      out.earlier = {items_before: before, items_after: after,
                     ms: after > before ? +(performance.now() - t1).toFixed(1) : null,
                     kept_top: scroller.scrollTop > 0};
    }
    log(out);
    log({phase: "done"});
  }
  addEventListener("load", () => run().catch(e => log({phase: "error", error: String(e && e.stack || e)})));
})();
