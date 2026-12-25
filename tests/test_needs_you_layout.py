"""Needs you on a phone never scrolls sideways.

Run by tests/run.py with every other tests/test_*.py; see tests/harness.py.

On the owner's iPhone the Needs you tab scrolled sideways: a card's header
row (kind, project, plan id, age, ×) was one line whose parts could not
shrink, so a long project name or plan id made the card -- and the tab --
wider than the screen; a long task id under Details ran past the edge as
text. The page is drawn here by a real layout engine (bin/layoutprobe.swift,
an offscreen WKWebView: node's stand-in DOM has no layout), with long
unbroken tokens in every field a card draws (tests/layout.py long_inbox),
and nothing may reach past the viewport -- no element, no run of text."""

from harness import *  # noqa: F401,F403

import layout


def _wide(r):
    return "; ".join(f"{x['el']} →{x['right']} ({x['text'][:30]})" for x in r["wide"][:6])


def test_needs_you_fits_a_phone_with_long_tokens():
    print("\nNeeds you, with long ids, paths, URLs, shas and plan commands, fits 375 and 430 wide")
    fix = layout.long_inbox()
    for w in (375, 430):
        try:
            r = layout.measure(fix, w)
        except Exception as e:      # couldn't run is not passed
            check(f"the page is laid out at {w}px (bin/layoutprobe.swift)", False, str(e)[-500:])
            continue
        check(f"{w}px: the phone layout, every card drawn (plan, Decide, Do, FYI)",
              r.get("phone") is True and r.get("cards", 0) >= 6, str(r)[:300])
        check(f"{w}px: no element and no text reaches past the screen's edge",
              r["nwide"] == 0, f"{r['nwide']} past it: {_wide(r)}")
        check(f"{w}px: the tab's box has nothing to scroll sideways, nor the page",
              r["box"]["scrollWidth"] <= r["vw"] and r["docWidth"] <= r["vw"], str(r["box"]))


def test_needs_you_long_headers_cut_not_widen():
    import visualizer as V
    print("\na card's header row cuts a long part with an ellipsis instead of widening the card")
    css = V.PAGE
    check("the header's parts may shrink and are cut with an ellipsis",
          ".icard .ihead > span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }" in css)
    check("its age and × keep their room, and its short kind chip is cut last",
          ".icard .ihead > .iage, .icard .ihead > button { flex: none; }" in css
          and ".icard .ihead > .ikind { flex: 0 0 auto; max-width: 50%; }" in css)
    check("a card wraps a long token anywhere, the task id under Details included",
          "min-width: 0; overflow-wrap: anywhere; }\n  .icard.k-failed" in css
          and ".icard .iraw .iid { font-family: var(--mono); margin-top: var(--sp-05); overflow-wrap: anywhere; }" in css)
    check("the phone's tab clips sideways only as a last guard",
          "overscroll-behavior: contain; overflow-x: hidden;" in css)
