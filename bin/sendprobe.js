// The dashboard's send probe: injected by `bin/dashshots --send-probe` into a
// copy of the dashboard (never the real one), ahead of the page's own script.
// With ?sprobe=<scene> it sends one message from the open thread's composer
// path (sendText) and plays the bot's side itself -- /api/send is answered
// here, never sent -- then counts how many times the message is drawn:
//   slow     /api/send answers after 6s; the turn starts, and the transcript
//            has the message, after 1.5s (the read beats the answer)
//   unknown  every try at /api/send comes back unknown (the answer was lost),
//            yet the message went: the transcript has it
//   viewer   an ordinary send, then the media viewer opened and closed
// The count, the sends and their ids are written over the page for the
// screenshot (green: once; red: otherwise) and logged to the harness (__BOT__).
(function () {
  const m = location.search.match(/[?&]sprobe=(\w+)/);
  if (!m) return;
  const scene = m[1];
  const BOT = "__BOT__";
  const log = e => fetch(BOT + "/probe/log", {method: "POST", mode: "no-cors", body: JSON.stringify(e)})
    .catch(() => {});
  const sleep = ms => new Promise(ok => setTimeout(ok, ms));
  const text = `probe ${scene}: is this drawn once?`;
  const realFetch = window.fetch.bind(window);
  const answer = obj => new Response(JSON.stringify(obj), {headers: {"Content-Type": "application/json"}});
  let sent = null;             // {at (ms), ts (iso), ref}
  const posts = [];
  window.fetch = async (url, opts) => {
    const u = String(url);
    if (u.startsWith("/api/send")) {
      const body = JSON.parse((opts && opts.body) || "{}");
      posts.push(body.client_id || "");
      if (!sent) sent = {at: Date.now(), ts: new Date().toISOString(),
                         ref: "probe-" + String(body.client_id || "x").slice(0, 8)};
      if (scene === "slow") { await sleep(6000); return answer({ok: true, key: body.key, ref: sent.ref, replies: []}); }
      if (scene === "unknown") {
        await sleep(700);
        return answer({ok: false, unknown: true, error: "no answer from the bot in time — it may still have gone through"});
      }
      await sleep(300);
      return answer({ok: true, key: body.key, ref: sent.ref, replies: []});
    }
    const r = await realFetch(url, opts);
    if (!u.startsWith("/api/session?") || !sent || Date.now() - sent.at < 1500) return r;
    // The bot's side: the turn under way, its transcript holding the message
    // -- once on a read that goes on from where the last stopped, and on every
    // read from the top (where the real transcript is re-read whole).
    const d = await r.json();
    const fromTop = /[?&]from=0(&|$)/.test(u);
    if (fromTop || !sent.delivered) {
      d.messages = (d.messages || []).concat([{role: "user", ts: sent.ts, blocks: [{type: "text", text}]}]);
      sent.delivered = true;
    }
    d.live = {ok: true, running: true, queued: [],
              turns: [{ref: sent.ref, state: "running", source: "dashboard", title: text}]};
    return answer(d);
  };
  function overlay(lines, good) {
    let d = document.getElementById("sprobe");
    if (!d) {
      d = document.createElement("pre");
      d.id = "sprobe";
      d.style.cssText = "position:fixed;left:8px;right:8px;top:8px;z-index:2147483647;margin:0;"
        + "white-space:pre-wrap;font:600 13px/1.35 ui-monospace,Menlo,monospace;color:#fff;"
        + "padding:8px 10px;border-radius:10px;pointer-events:none;opacity:.93";
      document.body.appendChild(d);
    }
    d.style.background = good === undefined ? "#444" : good ? "#1d6b35" : "#c0262d";
    d.textContent = lines.join("\n");
  }
  const copies = () => ["tmsgs", "tlive"].reduce((n, id) => {
    const el = document.getElementById(id);
    return n + (el ? (el.textContent || "").split(text).length - 1 : 0);
  }, 0);
  addEventListener("DOMContentLoaded", async () => {
    try {
      overlay([`send probe (${scene}): waiting for the thread…`]);
      for (let i = 0; i < 120; i++) {
        await sleep(250);
        if (typeof tview !== "undefined" && typeof active !== "undefined" && active &&
            tview.key === active.key && (tview.msgs || []).length) break;
      }
      await sleep(1000);
      sendText(text);
      let most = 0, viewer = "";
      for (let t = 0; t < 40; t++) {        // 10s, past the slow send's answer
        await sleep(250);
        if (sent && sent.delivered) most = Math.max(most, copies());
        if (scene === "viewer" && t === 12) {
          const media = (tview.files || []).filter(f => f.exists && (isImage(f) || isVideo(f)));
          if (media.length) { openMedia(media[0].path, "thread", false); viewer = "opened " + media[0].name; }
          else viewer = "no media in this thread to open";
        }
        if (scene === "viewer" && t === 20 && viewing) { closeViewer(); viewer += ", closed"; }
        overlay([`send probe (${scene}): ${sent && sent.delivered ? "in the transcript" : "on its way"}`,
                 `drawn ${copies()}× now, ${most}× at most`,
                 `${posts.length} send(s), ${new Set(posts).size} id(s)`].concat(viewer ? [viewer] : []));
      }
      const now = copies(), good = now === 1 && most === 1 && new Set(posts).size === 1;
      const lines = [`send probe (${scene}): ${good ? "drawn once" : "DRAWN " + Math.max(now, most) + "×"}`,
                     `drawn ${now}× now, ${most}× at most`,
                     `${posts.length} send(s), ${new Set(posts).size} id(s)`].concat(viewer ? [viewer] : []);
      overlay(lines, good);
      log({phase: "done", scene, ok: good, now, most, sends: posts.length, ids: new Set(posts).size, viewer});
    } catch (e) {
      overlay([`send probe (${scene}): error ${e && e.message}`], false);
      log({phase: "error", scene, error: String(e && e.message || e)});
    }
  });
})();
