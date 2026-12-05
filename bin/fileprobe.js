// The dashboard's file probe: injected by `bin/dashshots --file-probe` into a
// copy of the dashboard (never the real one), ahead of the page's own script.
// With ?fprobe=1 it waits for the seeded thread's files and, for its .zip,
// .json and unknown-type file in turn, clicks the chip the page drew (a real
// DOM click, so the page's own click guard sees it), and checks the page is
// still this page with the file's sheet open; that the sheet fetched the
// file for Share (a File iOS would accept: navigator.canShare); and that its
// Close brings the thread back. Each step goes to the harness (the stand-in
// bot, __BOT__) as a JSON line -- it photographs each -- and the lot is
// written over the page.
(function () {
  if (!/[?&]fprobe=1/.test(location.search)) return;
  const BOT = "__BOT__";
  const log = e => fetch(BOT + "/probe/log", {method: "POST", mode: "no-cors", body: JSON.stringify(e)})
    .catch(() => {});
  const sleep = ms => new Promise(ok => setTimeout(ok, ms));
  function overlay(lines, good) {
    let d = document.getElementById("fprobe");
    if (!d) {
      d = document.createElement("pre");
      d.id = "fprobe";
      d.style.cssText = "position:fixed;left:8px;right:8px;top:8px;z-index:2147483647;margin:0;"
        + "white-space:pre-wrap;font:600 12px/1.3 ui-monospace,Menlo,monospace;color:#fff;"
        + "padding:6px 8px;border-radius:10px;pointer-events:none;opacity:.9";
      document.body.appendChild(d);
    }
    d.style.background = good === undefined ? "#444" : good ? "#1d6b35" : "#c0262d";
    d.textContent = lines.join("\n");
  }
  addEventListener("DOMContentLoaded", async () => {
    try {
      overlay(["file probe: waiting for the thread's files…"]);
      const want = ["zip", "json", "xyz"];
      let chips = [];
      for (let i = 0; i < 240; i++) {
        await sleep(250);
        chips = want.map(x => [...document.querySelectorAll("a.fchip")]
          .find(a => (a.getAttribute("download") || "").toLowerCase().endsWith("." + x)));
        if (chips.every(Boolean)) break;
      }
      const lines = ["file probe"], results = [];
      for (let i = 0; i < want.length; i++) {
        const a = chips[i], r = {ext: want[i]};
        if (!a) { r.ok = false; r.error = "no chip"; results.push(r); lines.push(`✘ .${want[i]}: no chip drawn`); continue; }
        r.name = a.getAttribute("download");
        a.scrollIntoView({block: "center"});
        await sleep(300);
        const before = location.href;
        a.click();
        await sleep(800);
        r.same_page = location.href === before && document.visibilityState === "visible";
        r.sheet = fileSheetOpen();
        const box = document.getElementById("fsbox");
        r.text = box ? box.innerText : "";
        r.has = {share: !!document.getElementById("fsshare"), safari: !!document.getElementById("fssafari"),
                 safari_new_tab: (document.getElementById("fssafari") || {}).target === "_blank"};
        // Share: the file is fetched for it, and is one iOS would take.
        for (let j = 0; j < 40 && fileSheet && fileSheet.preparing; j++) await sleep(100);
        const f = fileSheet && fileSheet.file;
        r.share_file = f ? {name: f.name, type: f.type, size: f.size,
                            can_share: !!(navigator.canShare && navigator.canShare({files: [f]}))} : null;
        lines.push(`${r.same_page && r.sheet ? "✓" : "✘"} .${r.ext} ${r.name}: same page ${r.same_page}, sheet ${r.sheet}, `
                   + `share file ${f ? f.size + " B " + f.type + " ok " + r.share_file.can_share : "none"}`);
        overlay(lines);
        log({phase: "sheet", n: i + 1, ...r});
        await sleep(2500);                 // photographed
        const close = [...document.querySelectorAll("#fsbox button")].find(b => b.textContent.trim() === "Close");
        if (close) close.click();
        await sleep(500);
        r.back = !fileSheetOpen() && location.href === before && !!document.querySelector("a.fchip");
        r.ok = !!(r.same_page && r.sheet && r.has.share && r.has.safari_new_tab && r.share_file
                  && r.share_file.can_share && r.back);
        lines.push(`  closed: back in the thread ${r.back}`);
        overlay(lines);
        log({phase: "back", n: i + 1, ext: r.ext, back: r.back});
        await sleep(2000);
        results.push(r);
      }
      const good = results.length === want.length && results.every(r => r.ok);
      overlay(lines, good);
      log({phase: "done", ok: good, results});
    } catch (e) {
      overlay(["file probe failed: " + e], false);
      log({phase: "error", error: String(e)});
    }
  });
})();
