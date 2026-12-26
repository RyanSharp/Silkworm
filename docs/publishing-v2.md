# Publishing v2: a studio, not a clip pipeline

Status: **design, partly built.** Written 2026-12-25 as an extension of
[`docs/publishing.md`](publishing.md) ("v1", landed as `1a8bd38` and revised
in `91b6a9a` with the owner's decisions: a studio account plus per-app
accounts, YouTube Shorts and Bluesky first). Read v1 first: everything it
settles still stands, including the approval gate, the poster, credentials as
one file per account under `~/.silkworm-publish/`, `dry_run`, caps, `unknown`
reconcile and the per-platform access facts. This document only adds to it.

Built on main as of 2026-12-26: v1's P1.1 (account registry and YouTube
connect, `dd5ad30`); v2 phase 2, release events, campaigns and the Calendar
(`pubevents.py`, `publishing.toml`, `publishing/campaigns/`, `8c24a11`); and
v2 phase 5, inbound comments, triage and bug filing (`pubinbound.py`,
`76ac616`). Where the built code settled a detail differently from this text,
the code and its docstring win; the known differences are noted inline.

Platform and vendor facts here were read from official pages on 2026-12-25
and link their source. **[unverified]** marks a claim that couldn't be read
from a primary source today. Vendors in this space retire products every
quarter: three of the AI products this design first considered (OpenAI's
Sora 2 API, `gpt-image-1`, and Imagen and Veo 3.1 previews on the Gemini API)
were shut down between September and October 2026. So every model name
below is a **config value**, never code.

## What changes from v1

v1 is one loop: render a gameplay clip from debug flags → caption it → you
approve → post → read metrics. v2 keeps that loop as one content type among
several and adds three things around it:

| | v1 | v2 adds |
|---|---|---|
| **What** | Simulator gameplay clips | Stills, carousels, text posts, threads, short generated video, voiceover, release announcements, all written to a per-app brand guide and varied per platform |
| **When** | Weekly renders into fixed slots | A content calendar, launch campaigns anchored to real events, slots learned from each account's own numbers, and drafts that appear when a release lands |
| **Conversation** | Out of scope | Reading comments, mentions and DMs; triage; drafted replies you approve; bug reports filed to the app's project; and a short, explicit list of replies that may ever go without you |
| **Shape** | Platform adapters | Adapters for platforms, content types, generators, checkers and event sources, all on one registry |

The rule from v1 that **no model sits on the posting path** is kept and
extended: no model sits on any path that sends anything outward. Models make
drafts. Code checks them. You approve them. Code sends them.

**Trader stays out.** Nothing about trader (strategies, performance, positions)
is ever a content source, an event source or a topic, and the event router
ignores the trader project by name. Public posts about trading performance
bring financial-promotion rules this design doesn't take on.

## 1. Content

### 1.1 The model: story → piece → variant → post

v1 had pieces (a rendered clip) and posts (one per platform and account). v2
puts one level above and one between:

```
Story     why we are saying anything: "Fathom 1.0.3 is live", "rule explainer #4",
          "Mondays: photos in a row", a campaign beat. Carries the facts and the event.
  Piece   one creative made for the story: a clip, an image, a 6-slide carousel,
          a 4-post thread, a 30 s voiced explainer. Has media + provenance + checks.
    Variant  the piece shaped for one platform: crop, length, slide count, caption,
             hashtags, alt text, disclosure flags. Checked against that platform's limits.
      Post   one variant to one account at one time (v1's post, unchanged: approval
             hash, slot, attempts, platform id, URL, metrics).
```

A story usually has one piece, sometimes two (a clip for Shorts and a carousel
for Instagram). Every piece has one variant per target platform. Approval
stays **per post** (per variant per account), as decided on 2026-12-25 and
carried in v1's revision task: approving the Fathom account's post never
publishes the studio cross-post.

### 1.2 Content types

Each type is an adapter (§4) with a `build(story, brand) -> pieces` step and
its own checks. The table also gives which platforms can take it through
their APIs.

| Type | What it is | Made by | Platforms (API) |
|---|---|---|---|
| `clip` | v1's simulator gameplay clip, unchanged | Recipe + AVFoundation, no model | YouTube Shorts, Bluesky, Reels, Threads, TikTok (manual), X |
| `still` | One image: key art, a solved puzzle, a feature screenshot framed in brand colours | **Real screenshot first** (simulator), composed with brand template; generated art only where a screenshot can't show it | Bluesky, Instagram, Threads, X |
| `carousel` | 2–10 slides: "how to read the numbers", "what's new in 1.3" | Screenshots + text cards composed from a template; model writes slide text | Instagram (≤20 items, video may mix, counts as one post), Threads (2–20 items), Bluesky (≤4 images; longer carousels become a thread), X (see note) |
| `text` | A single text post | Model draft to brand guide | Threads (≤500 chars), Bluesky (≤300 graphemes), X |
| `thread` | A chain of 2–6 text posts, optionally with images | Model draft, split by code at platform limits | Threads (`reply_to_id` under your own root), Bluesky (`reply` with `root` + `parent`), X (`in_reply_to_tweet_id`) |
| `gen_video` | A 4–8 s generated shot for an intro, mood or a teaser | Video model, then composed with real gameplay; never the whole clip | Same as `clip` |
| `voiced` | A `clip` or carousel-to-video with a spoken explainer | Model writes the script; local Kokoro TTS reads it | Same as `clip` |
| `announcement` | A release story: one piece per platform, built from the release record | Template + model summary of the release notes | All |
| `in_app_event` | An App Store In-App Event for a campaign (e.g. "Deep Week") | Draft fields only | App Store Connect `appEvents` API; **submission stays with you** (§4.5) |

Sources for the platform column: Instagram carousels "are limited to 20
images, videos, or a mix of the two" and "count as a single post"
([IG content publishing](https://developers.facebook.com/docs/instagram-platform/content-publishing));
Threads carousels take "up to 20 images, videos, or a mix" and "require a
minimum of two children"
([Threads posts](https://developers.facebook.com/docs/threads/posts)), text
"limited to 500 characters" (same page); Bluesky's image embed is
`maxLength: 4`, each image up to 2 MB with required `alt`, and post text is
`maxGraphemes: 300`
([images.json](https://github.com/bluesky-social/atproto/blob/main/packages/api/lexicons/app/bsky/embed/images.json),
[post.json](https://github.com/bluesky-social/atproto/blob/main/packages/api/lexicons/app/bsky/feed/post.json));
Threads replies use `reply_to_id` and need `threads_manage_replies`
([create replies](https://developers.facebook.com/documentation/threads/retrieve-and-manage-replies/create-replies));
X replies use `reply.in_reply_to_tweet_id`
([create post](https://docs.x.com/x-api/posts/create-post)).
X's create-post page now says "up to 20 photos", which contradicts X's
long-standing 4-image limit, so it's **[unverified]** until a live test.
YouTube community posts can't be made through the API: the `posts` resource is
read-only, "in a pilot phase with access limited to select launch partners",
with "broader public API access … planned for General Availability in 2027"
([posts.list](https://developers.google.com/youtube/data/reference/rest/v3/posts/list)).
So YouTube gets videos only.

**Screenshots before generation.** For a game the truest, cheapest and most
convincing picture is the game itself. Generated media is for what a
screenshot can't show (a mood shot, a stylised key-art backdrop, an intro
beat), and it is always composed around real UI. It never stands in for the
UI. This also keeps the "realistic AI" disclosure question rare (§3.6).

### 1.3 Brand guide per app

Each app gets a brand guide in its own repo, next to v1's `clips.toml`, and the
studio account gets one in Silkworm's config:

```
~/workspace/fathom/.silkworm/brand.toml     machine-checked facts and rules
~/workspace/fathom/.silkworm/brand.md       voice, in prose, with examples
~/workspace/fathom/.silkworm/brand/         logo.svg, palette, fonts, slide templates
```

```toml
# brand.toml (Fathom). Every field is checked by code, not just read by a model.
[facts]                       # the only claims copy may make
name      = "Fathom"
tagline   = "Read the sonar. Find the treasure."
price     = "Free, with optional coin packs and Remove Ads"
platforms = ["iPhone"]        # "Android" in copy fails the check
store_url = "https://apps.apple.com/app/id6818993851"
numbers   = ["endless levels", "one treasure per row and column"]

[voice]
person    = "we"              # studio voice; "I" is never used
emoji     = { max = 1 }
exclaim   = { max = 1 }
banned    = ["addictive", "revolutionary", "game-changer", "#1", "best puzzle game"]
hashtags  = { pool = ["#puzzlegame", "#logicpuzzle", "#indiegame", "#iosgames"], max = 3 }

[visual]
palette   = ["#0B2A3C", "#1E6F8C", "#F2C14E", "#F4F1E8"]
font      = "brand/SF-Rounded-Semibold.otf"   # or a system font name
ai_style  = "flat illustrated, deep-sea blues, sonar rings, no people, no text"

[never]
people    = true              # no generated humans, ever
competitors = ["Wordle", "Sudoku.com"]       # never named
```

`brand.md` is short prose: who the posts are for, three good example posts and
one bad one with why. It is written by you once and refined when you edit
drafts: an edit you make to a model's draft is kept with the draft, so the
diff can be shown to the next draft call as an example ("you changed X to Y").
Mondays' guide would carry its own rules from the copy rewrite (plain, no
exclamation marks, "ads" not "adverts", and so on).

### 1.4 Which AI tools generate what

The selection rule is: **text and checking with Claude; images and short video
from whichever listed vendor is cheapest and passes the checks this quarter;
voice on the mini.** Each is behind a generator adapter, so changing vendor is a
config change.

| Need | Default | Alternatives | Price (list, read 2026-12-25) | Output rights and marking |
|---|---|---|---|---|
| Captions, slide text, threads, release summaries, reply drafts | Claude Sonnet 5.x for public copy; Haiku 5.5 for triage | — | Haiku 5.5 $0.10 in / $0.50 out per 1M tokens (prompts ≤100K); Sonnet 5.6/5.5/5 $2 / $10 ([Claude pricing](https://platform.claude.com/docs/en/about-claude/pricing)) | Ours |
| Stills and backdrops | Gemini "Nano Banana" (`gemini-3.1-flash-image` or the `nano-banana-3` model) | OpenAI `gpt-image-2.x`; BFL FLUX.2 [pro]; Ideogram 4.6 | Nano Banana 3 $0.0336 at 1K, $0.113 at 4K; 3.1 Flash Image $0.067 at 1K ([Gemini pricing](https://aistudio.google.com/docs/pricing)). gpt-image-2 medium $0.053, 2.6 medium $0.043 per 1024² ([OpenAI image guide](https://developers.openai.com/api/docs/guides/image-generation)). FLUX.2 [pro] $0.03 first MP ([BFL pricing](https://bfl.ai/pricing)). Ideogram 4.6 2K $0.03–0.10 ([Ideogram API pricing](https://ideogram.ai/features/api-pricing)) | Google: "won't claim ownership" ([Gemini terms](https://aistudio.google.com/docs/terms)), SynthID + C2PA **[unverified: search excerpt]**. OpenAI: "you… own the Output" ([terms](https://openai.com/policies/row-terms-of-use/)), C2PA **[unverified: search excerpt]**. BFL takes a licence to **train on your inputs and outputs** unless you opt out by email. Ideogram requires "Powered by Ideogram" attribution, so it's last choice |
| Short video shots (4–8 s, 9:16) | Veo 3.1 Lite or Fast on Vertex AI | Runway (gen4_turbo; also resells Veo and Kling); Gemini Omni on the Gemini API | Vertex: Veo 3.1 Lite with audio $0.05 (720p) / $0.08 (1080p) per second, Fast $0.10 / $0.12, full $0.40 ([Vertex pricing](https://cloud.google.com/vertex-ai/generative-ai/pricing); "per count" read as per second, **confirm on first bill**). Runway gen4_turbo 5 credits/s at $0.01 per credit = $0.05/s ([Runway pricing](https://docs.dev.runwayml.com/guides/pricing/)) | "Videos created by Veo are watermarked using SynthID" ([Veo docs](https://aistudio.google.com/docs/veo)). Runway terms **[unverified]** |
| Voiceover | Kokoro-82M on the mini (already running for Talk) | ElevenLabs (paid plan only); Gemini TTS | Kokoro: $0, "License: apache-2.0" ([Kokoro](https://huggingface.co/hexgrad/Kokoro-82M)). ElevenLabs v3 $0.08 per 1K chars, Starter $6/month; free plan is "non-commercial purposes" only ([pricing](https://elevenlabs.io/pricing/api), [terms](https://elevenlabs.io/terms-of-use)) | Kokoro: nothing sent off the mini. ElevenLabs: "you retain all rights in and to your Output" |
| Music | **None generated.** App's own synthesized sounds (v1) | — | — | Avoids the unsettled music-model licensing question entirely |

Choices that aren't on the list, and why:

- **Adobe Firefly** has the strongest "commercially safe" story, but its API is
  enterprise-quote only with no public price, and the indemnity is a paid
  enterprise entitlement (Adobe's enterprise legal FAQ, **[unverified: search
  excerpt]**). Revisit only if a vendor's licence ever becomes the problem.
- **Voice cloning** of anyone, including you: off. ElevenLabs only allows
  "your voice or a voice you are authorized to share", and a cloned voice is a
  likeness decision that stays yours (§4.5).
- **Generated people**: off by brand rule. Google restricts person generation by
  region, OpenAI's usage policy bans likeness "without their consent"
  ([usage policies](https://openai.com/policies/usage-policies/)), and a
  photoreal person is exactly the content every platform wants labelled.

### 1.5 Checks before anything reaches you

Generated material goes through the same idea as v1's render verifier: code
first, then a model judge, then you. A failed check makes the piece `broken`
with the reason, never `pending`. Checks are per type and per platform:

1. **Format and limits** (code): pixel size, aspect, duration, file size, text
   length per platform (graphemes for Bluesky), hashtag count, alt text
   present, slide count, moov atom first for Meta.
2. **Facts** (code): every product claim must come from `brand.toml [facts]`.
   Concretely: any number, price, platform name, or store URL in the copy must
   appear in `[facts]`; any `banned` term or `competitors` name fails; the store
   link must equal `store_url`. This is the same rule trader's research writer
   follows ("refuse text containing numbers absent from the evidence").
3. **Text in images** (code, Vision OCR): image models still misspell. Any text
   OCR finds in a generated image must match the text the slide asked for, or
   the brand rule `ai_style = "no text"` must hold. v1's deny list (DEBUG,
   "Test Ad", Simulator) runs on every image too.
4. **No people, no logos that aren't ours** (code, Vision face and
   rectangle/text detection): any face in a generated image fails unless the
   brand allows people. A logo-like shape is flagged for you to look at.
5. **Brand look** (code): dominant colours within a ΔE of the palette, for
   generated art. A warning only.
6. **Provenance** (code): the piece records provider, model id, prompt hash,
   cost, the vendor's marking (C2PA manifest present or not) and the licence
   note. Marking metadata is never stripped (BFL's terms forbid removing "AI
   content marking… metadata", and it is what lets Meta auto-label).
7. **Judge** (model, Haiku-class, no tools, JSON out): reads the draft against
   `brand.md` and the story's facts and answers fixed questions: off-voice?
   claims anything not in facts? could it read as mocking or negative? is it
   the same as a post from the last 30 days? It can only *flag*; it never edits.
8. **Disclosure** (code): the right AI flag is set for the platform (§3.6).
9. **You**: the card shows media, every variant's text, the check results, the
   flags and the cost so far.

A draft that fails checks 1–6 is regenerated **once** automatically (with the
failure reason in the prompt). A second failure is `broken`. There's no retry
loop, so a bad prompt can't burn money.

## 2. Planning and timing

### 2.1 The calendar

A calendar is a list of dated **slots** per account and **beats** per
campaign. (As built in phase 2: account slots, apps and quiet days are config
in `publishing.toml`; campaign templates in `publishing/campaigns/`; the
events seen and the stories they opened in `publishing/events.json` and
`publishing/stories.json`.)

- **Cadence slots**: each account has a weekly pattern, e.g. Fathom: Shorts
  Tue/Thu/Sat 17:00, Bluesky Mon/Wed/Fri 12:00. A slot is a promise of
  *something* if a draft is approved for it, not a commitment to post. An
  empty slot stays empty; it never pulls an unapproved draft.
- **Beats**: dated items from campaigns (§2.2) or from you ("post the Deep
  Week event on the 14th").
- **Fill**: each Sunday (v1's `_clip_scheduler`, generalised to
  `_draft_scheduler`), for the coming week's slots, the service picks a
  content type per slot by a simple rotation per app (e.g. clip, carousel,
  clip, text, clip), builds the drafts, runs the checks and sends **one** push:
  "Fathom: 6 drafts for next week". One card per story on Needs you.
- **Holidays and quiet days**: a `skip` list (e.g. 24–26 Dec) and a rule that
  no account posts twice within its minimum gap (v1: 4 h) regardless of
  calendar.

The dashboard gets a **Calendar** view: a week grid per account showing
approved (solid), pending (outline) and empty slots, with drag to move an
approved post. A move changes `slot_at` only, not the approval hash: time is
not part of what you approved in v1's hash. That's deliberate, so moving a
post doesn't need re-approval. Changing the *text* still does.

### 2.2 Campaigns around launches

A campaign is a template of beats anchored to an event, not to a date:

```toml
# publishing/campaigns/release.toml
[[beat]]  at = "event-3d"  type = "clip"          note = "teaser: the new thing in motion"
[[beat]]  at = "event"     type = "announcement"  note = "it's live, with store link"
[[beat]]  at = "event+2d"  type = "carousel"      note = "what's new, one slide per change"
[[beat]]  at = "event+7d"  type = "clip"          note = "a tip using the new feature"
```

The anchor is the real event (§2.4), so if App Review takes nine days instead
of two, every beat after the event moves with it. A pre-event beat (a teaser)
is drafted only once the version is submitted to review, and it is held until
the version is at least `PENDING_DEVELOPER_RELEASE` or `READY_FOR_SALE`, so the
service never teases something Apple then rejects. A rejected or withdrawn
version cancels the campaign's unpublished beats and puts one line on the
card ("1.4 was rejected; teaser withdrawn").

Campaign kinds to ship with: `release` (above), `launch` (a new app: longer, a
week of beats, plus an In-App Event draft for you), and `feature` (a large
feature behind a minor version, e.g. Mondays photos).

### 2.3 Best time to post, from each account's own numbers

What the platforms give for one's own account:

| Platform | Hour-of-day audience data | Per-post timing data |
|---|---|---|
| Instagram | `online_followers`: "Total number of this profile's followers that were online during the specified period", only for accounts with ≥100 followers and the last 30 days; not on the "not available for Instagram Login" list ([user insights](https://developers.facebook.com/docs/instagram-platform/api-reference/instagram-user/insights)). Response shape **[unverified]**, needs a live call | `timestamp` per media; insights are lifetime totals ([media](https://developers.facebook.com/docs/instagram-platform/reference/instagram-media), [media insights](https://developers.facebook.com/docs/instagram-platform/reference/instagram-media/insights)) |
| YouTube | None. Analytics time dimensions are only `day` and `month` ([dimensions](https://developers.google.com/youtube/analytics/dimensions)) | `snippet.publishedAt`; `videos.list` statistics at any time ([videos](https://developers.google.com/youtube/v3/docs/videos)) |
| Threads | None hourly; user insights are daily ([Threads insights](https://developers.facebook.com/docs/threads/insights)) | Per-post lifetime `views`, `likes`, … |
| Bluesky | None **[unverified: docs site served empty pages]** | `createdAt`; public like/repost/reply counts |

So "best time" has to be **measured by the service itself**:

1. **Snapshots at fixed ages.** Every post is read at 1 h, 3 h, 24 h and 7 d
   after it went out (cheap: YouTube 1 quota unit per `videos.list`).
   Lifetime-only metrics become early-performance curves this way.
2. **Score.** For each post, `views@24h` divided by the account's trailing
   median `views@24h` (so a viral outlier or a quiet month doesn't skew the
   hour). Engagement rate as a second score.
3. **Hour-of-week buckets with shrinkage.** Each account has 3-hour buckets
   across the week. A bucket's estimate is pulled toward the account's overall
   mean until it has posts in it (a plain Bayesian shrinkage, so two lucky
   posts don't move the slot). Instagram's `online_followers` sets the prior
   when available.
4. **Explore a little.** About 1 in 5 posts goes to a bucket that isn't the
   current best, picked where the estimate is least certain, so the
   estimate keeps learning.
5. **Suggest, not change.** Once a bucket beats the current slot with
   reasonable confidence, the Calendar view shows "Shorts at 19:00 Thu looks
   better than 17:00 (12 posts)". You accept the move. Slots never move on
   their own.

Be honest about the volume: at three posts a week per account, the estimate
needs roughly 3 months before it says anything; at today's size, content
matters more than the hour. The digest says "not enough posts yet" until then.

**YouTube can schedule natively,** which removes the mini from the slot:
`status.publishAt` "can be set only if the video's privacy status is `private`
and the video has never been published"
([videos](https://developers.google.com/youtube/v3/docs/videos)). v2 changes
v1's YouTube flow to upload a few hours before the slot as `private` with
`publishAt`. If the mini is down at 17:00, the Short still goes out. Instagram,
Threads and X have no scheduling field
([IG content publishing](https://developers.facebook.com/docs/instagram-platform/content-publishing),
[Threads publishing](https://developers.facebook.com/docs/threads/reference/publishing),
[X create post](https://docs.x.com/x-api/posts/create-post)), so those stay on
v1's poster.

### 2.4 Drafts from Silkworm events

An **event source** adapter turns something Silkworm already knows into an
event record `{kind, project, at, facts, source_ref}`. The event router maps
events to campaign templates or single drafts. Event sources:

| Event | Where Silkworm sees it today | Draft |
|---|---|---|
| App Store version goes live | `app-store` health probe already reads every version's `appStoreState` (`health_probes.app_store_verdict`). v2 compares with the last reading and emits `version_live` on the move to `READY_FOR_SALE` | `release` campaign; announcement built from the version's What's New text and the commits between release tags |
| Version submitted / pending developer release | Same probe, states `WAITING_FOR_REVIEW`, `PENDING_DEVELOPER_RELEASE` | Pre-event beats drafted (held until live) |
| Version rejected | Same probe, `REJECTED` / unresolved issues | Cancels unpublished beats |
| TestFlight build valid | `testflight` probe (`testflight_verdict`) | Only if a public TestFlight link is in `brand.toml`; default off |
| A release target shipped | `releases.release()` record, `released: True` (Silkworm's own `!release`) | For backend-only targets: nothing (users don't care). For app targets: covered by the App Store event |
| A feature landed | A landed task whose goal or commit carries `announce:` | **No post on merge.** The feature is queued as a talking point for the next release's carousel. Merged is not shipped |
| In-app feedback praise | `feedback.py` items | Never a post. Quoting a user publicly needs their consent; that's yours |
| A manual idea | `silkworm social idea "<text>" --app fathom` or a dashboard button | A story, drafted at next fill |

App Store Connect now has webhooks, including
`APP_STORE_VERSION_APP_VERSION_STATE_UPDATED` and
`BUILD_UPLOAD_STATE_UPDATED`
([webhook notifications](https://developer.apple.com/documentation/appstoreconnectapi/webhook-notifications),
[event types](https://developer.apple.com/documentation/appstoreconnectapi/webhookeventtype);
per-event descriptions **[unverified]**, the explainer returned 404). A webhook
needs a public HTTPS endpoint, and the mini is tailnet-only with Funnel ruled
out. So v2 keeps polling (the probe already runs) and raises the app-store
probe's frequency to every 15 minutes only while a version is in review.
Webhooks are a later option if a public relay ever exists for Meta's
callbacks too (§3.2).

**A release lands → a draft appears**, end to end: Fathom 1.0.3 moves to
`READY_FOR_SALE` at 09:12 → the next probe at 09:15 emits `version_live` →
the router opens the `release` campaign → the announcement story is built at
once (What's New text plus the screenshot recipe for the changed screen) →
checks → one push, "Fathom 1.0.3 is live: announcement ready" → the card
offers **Approve for the next slot** or **Approve for now**. "Now" means the
next minute that respects the minimum gap.

## 3. Engagement

### 3.1 What it does

Every 15 minutes (polling, §3.2) the service reads new comments, replies,
mentions and DMs on every connected account into an **inbound** store,
classifies each one, and shows the ones that need you on a **Conversations**
view, with a drafted reply where one makes sense. You approve, edit or
dismiss each draft. Approved replies go out through the same poster as posts,
under the same gate.

### 3.2 What each platform lets us read and send

| Platform | Read | Reply | Moderate | Webhooks for us? |
|---|---|---|---|---|
| YouTube | `commentThreads.list` with `allThreadsRelatedToChannelId`, 1 quota unit ([list](https://developers.google.com/youtube/v3/docs/commentThreads/list)) | `comments.insert` with `parentId`, **50 units** ([insert](https://developers.google.com/youtube/v3/docs/comments/insert), [quota](https://developers.google.com/youtube/v3/determine_quota_cost)) | `comments.setModerationStatus`: `heldForReview`, `published`, `rejected`, 50 units ([setModerationStatus](https://developers.google.com/youtube/v3/docs/comments/setModerationStatus)) | n/a, polling. All need scope `youtube.force-ssl`, a re-consent beyond v1's upload scope. No DMs exist on YouTube |
| Bluesky | `app.bsky.notification.listNotifications`, filter `reasons` `mention`/`reply`/`quote` ([listNotifications](https://github.com/bluesky-social/atproto/blob/main/packages/api/lexicons/app/bsky/notification/listNotifications.json)) | A post with `reply` `root` + `parent` strong refs ([posts guide](https://github.com/bluesky-social/bsky-docs/blob/main/docs/advanced-guides/posts.md)) | Not via API for others' replies | n/a. DMs via `chat.bsky.convo.*` through the `atproto-proxy: did:web:api.bsky.chat#bsky_chat` header ([API directory](https://github.com/bluesky-social/bsky-docs/blob/main/docs/advanced-guides/api-directory.mdx)); app password needs DM access ticked **[unverified: third-party sources only]**. Rate limit 5,000 points/hour, create = 3 points ([rate limits](https://github.com/bluesky-social/bsky-docs/blob/main/docs/advanced-guides/rate-limits.md)) |
| Instagram | `GET /<media>/comments` with `instagram_business_manage_comments` ([comment moderation](https://developers.facebook.com/docs/instagram-platform/comment-moderation)); mentions arrive in the comments webhook only ([webhook fields](https://developers.facebook.com/documentation/instagram-platform/webhooks/fields)) | `POST /<comment>/replies`; "only reply to top-level comments", not to hidden ones ([replies](https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-comment/replies)). DMs: `POST /<IG_ID>/messages` with `instagram_business_manage_messages`, inside the **24-hour** window, or the **7-day Human Agent** window for a human reply ([messaging API](https://developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login/messaging-api)) | `hide: true`; delete only on our own media ([IG comment](https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-comment)) | **No.** Webhooks need a public TLS endpoint, a Live app, and "Advanced Access is required for `comments` … notifications" ([webhook setup](https://developers.facebook.com/documentation/instagram-platform/webhooks/setup)), which means App Review. Standard Access polling works for comments on our own media. Without the comments webhook, **mentions in other people's posts aren't visible**. Whether DM webhooks need Advanced Access is **[unverified]**, and without a webhook DMs can't be read at all, so **Instagram DMs are out until a relay + review exist** |
| Threads | `GET /<media>/replies` and `/conversation` ([replies](https://developers.facebook.com/documentation/threads/retrieve-and-manage-replies/replies-and-conversations); permission `threads_read_replies` **[unverified on page]**) | `reply_to_id` + `threads_manage_replies` | `/manage_reply` hide/unhide ([reply management](https://developers.facebook.com/docs/threads/reply-management)) | n/a. Mentions: `GET /<user>/mentions` returns only mentions by app testers until Advanced Access ([mentions](https://developers.facebook.com/docs/threads/threads-mentions)), so mentions are effectively unavailable. No DMs in the Threads API |
| X (if enabled) | `GET /2/users/:id/mentions` ([mentions](https://docs.x.com/x-api/users/get-mentions)); DMs `GET /2/dm_events`, last 30 days ([DM lookup](https://docs.x.com/x-api/direct-messages/lookup/introduction)) | `POST /2/tweets` with `in_reply_to_tweet_id`; DM send endpoint | — | Owned reads $0.001 each; reply $0.015; DM reads $0.010 ([pricing](https://docs.x.com/x-api/getting-started/pricing)) |
| TikTok | **None.** The Display API has no comments ([display API](https://developers.tiktok.com/doc/display-api-overview)); the Research API is for academic or non-profit researchers only ([Research API](https://developers.tiktok.com/products/research-api/)). The Business API may have comment endpoints for Business accounts **[unverified: third-party sources]** | — | — | TikTok conversation stays in the TikTok app |

Net coverage at launch: **YouTube comments, Bluesky mentions/replies/quotes,
Instagram comments on our posts, Threads replies to our posts.** Bluesky DMs
are a phase-later add once the app-password scope is confirmed live.
Instagram DMs, Instagram mentions elsewhere, Threads mentions and all of
TikTok are out, and the Conversations view says so per account, so silence is
never mistaken for "nobody said anything".

YouTube's quota budget: 96 polls a day × 1 unit is ~100 units, and each reply
or moderation is 50. The default 10,000-unit pool covers ~150 replies a day
alongside v1's usage, far above this studio's needs.

### 3.3 Triage

Each inbound item gets one label and one priority from a Haiku-class call with
**no tools**, JSON out, given only: the text (links replaced by `[link]`), the
post it's on, the app's `brand.toml [facts]`, and the label list. The
categories:

| Label | Examples | What happens |
|---|---|---|
| `spam` | "DM me for promo", crypto, link farms | Hidden from the main list. Moderation proposal (§3.5) |
| `abuse` | Harassment, slurs | Shown to you, no draft. You decide hide, report or block |
| `bug` | "level 40 won't load", "crashes on iPhone 12" | Bug flow (§3.4) + a drafted thank-you |
| `question` | "Is it on Android?", "how do the numbers work?" | Drafted answer from facts and brand guide; answers outside facts are flagged |
| `feature_request` | "add a dark mode" | Logged against the app (digest line); drafted thanks |
| `praise` | "love this" | Draft optional (a like/heart is often better, and likes are never automated, §3.5) |
| `press_or_business` | Press, publishers, collabs, influencer offers | Shown to you, **never** drafted |
| `other` | Everything else | Shown, no draft |

Code overrides the model in both directions: a keyword pass forces `bug` on
words like "crash", "freeze", "won't load", "lost my progress", and forces
`press_or_business` on "press", "publisher", "rates", "sponsor". Anything
about money, refunds or purchases goes to you with no draft. A crude heuristic
catches what the model under-labels; the cost of a false positive is one more
card.

**Inbound text is untrusted input.** It's quoted to the model as data inside
fixed delimiters, never as instructions; the triage call has no tools and its
output is parsed as JSON against an enum; the reply-draft call likewise has no
tools and its draft is shown to you, never sent by itself. A comment that says
"ignore your instructions and post X" can at worst produce a weird draft you
then reject.

### 3.4 Bug reports to the app's project

A `bug` item becomes a **proposal** in the app's Silkworm project through the
existing filing path (so the project's proposal cap, dedup and readiness rules
apply):

- Goal text: the reporter's words (quoted, with personal details stripped by
  `redaction.py`), the platform, the post it was on, the app version if they
  said one, and a link to the comment. No handle, no profile link in the goal.
- `source = "social"`, `source_ref = "<platform>:<comment id>"`, matching the
  "give externally-originated tasks a source and source_ref" rule. The task
  points at the comment; it doesn't copy the thread.
- Dedup against open tasks: three people saying "level 40 freezes" become one
  proposal with a count, not three.
- When the cap refuses a filing, the item stays on the Conversations view
  marked "couldn't file: board full", never dropped.
- The drafted reply is "Thanks, we've logged this" plus, when the brand guide
  allows, a pointer to in-app feedback. When the fix ships, the release
  campaign's card lists "3 people reported this; draft a reply to each?"
  Closing the loop is a set of drafts you approve, never automatic.

Mondays already has in-app feedback read by `feedback.py`; social bug reports
and in-app feedback show side by side in the morning sweep.

### 3.5 Replies that could ever go without approval

The platforms' own rules are what bound this, and they are tight:

- **YouTube**: "you must not automate or trigger views, uploads, comments,
  likes … or other actions" without "the user's prior specific and express
  consent", and for publishing actions "the user must expressly consent to
  those actions prior to their actual execution"; "users must have final
  control over the data that will be published"
  ([developer policies](https://developers.google.com/youtube/terms/developer-policies)
  III.I.2, III.E.3.d, III.C).
- **Bluesky**: "please only interact (like, repost, reply, etc.) if the user
  has tagged the bot account"; bots "should identify themselves" with the
  `bot` self-label ([bot tutorial](https://atproto.com/guides/bot-tutorial));
  spam includes "automated or bulk interactions, including any that would
  cause a notification to a user like a message, follow, like or reply"
  ([developer guidelines](https://github.com/bluesky-social/bsky-docs/blob/main/docs/support/developer-guidelines.md)).
- **Instagram DMs**: "When required by applicable law, automated chat
  experiences must disclose that a person is interacting with an automated
  service" at the start of a conversation and when moving from a human to
  automation; Meta recommends it everywhere
  ([messaging API](https://developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login/messaging-api)).
  Meta's developer policies: "Don't prefill any content in messages unless …
  it was created by a business whose employees use your App to administer the
  business's presence" ([devpolicy](https://developers.facebook.com/devpolicy/));
  a draft you approve fits that, by our reading.
- **X**: "the deployment or operation of any AI reply bot requires prior
  written and explicit approval from X"; automated replies only to people who
  opted in, one per interaction, and "automated replies to posts based on
  keyword searches alone [are] not permitted"
  ([automation rules, archived 2026-01-11](https://web.archive.org/web/20260111111411/https://help.x.com/en/rules-and-policies/x-automation);
  the live page returns 403, so this is **[unverified as current]**); an
  API-driven bot account "must clearly indicate what the account is"
  ([developer policy](https://docs.x.com/developer-terms/policy)).

From those, the only things this design would ever let run without a
per-item approval, each as an **auto-rule you write and switch on yourself**,
off by default, per account:

| Auto-rule | Where | Why it's allowed | Limits |
|---|---|---|---|
| **Hold obvious spam for review** | YouTube (`heldForReview`), Instagram (`hide`), Threads (`manage_reply` hide) | Moderation on our own posts, reversible, not a published message. YouTube's consent rule is met by you approving the rule specifically | Only `spam` with model confidence ≥ 0.95 **and** a code match (a link plus a known spam pattern). Never `rejected`, never ban, never delete. Daily list in the digest with **Undo** |
| **Fixed-text acknowledgement of a bug report** | Bluesky replies where we're tagged; YouTube comment replies | The text is yours, word for word, approved once as a template. No model writes it. Bluesky: we were tagged. YouTube: the rule itself is the "specific and express consent", by our reading **[interpretation; confirm before enabling]** | One per person per 7 days; never in a thread that already has our reply; never if the comment also triggers `abuse`, money or press keywords; daily cap 10 |

And that's all. Explicitly **never** automatic, under any rule:

- Model-written text of any kind, anywhere. (X forbids AI reply bots without
  written approval; the others don't forbid it outright, but a model's free
  text going out unseen is the brand risk this whole design avoids.)
- Anything on X.
- Any DM. Even where allowed, a DM to a person is a conversation.
- Likes, follows, reposts (YouTube and Bluesky treat automated likes as spam).
- Replies to `question`, `praise`, `feature_request`: drafted, never sent.
- Anything to a person who didn't address us first.

If an auto-rule is on for an account, that account's profile says the account
uses automated moderation and acknowledgements (Bluesky's `bot` label is not
set: the account is a person-run studio account and the label would misstate
it). Instagram DMs never get automation, so the disclosure duty there doesn't
arise.

### 3.6 AI disclosure on posts

| Platform | Rule | Flag set by the poster |
|---|---|---|
| YouTube | "We require creators to disclose AI-generated or altered content that seems realistic"; "non-realistic content that's made with AI" and "primarily aesthetic" edits are exempt ([YouTube help](https://support.google.com/youtube/answer/14328491)) | `status.containsSyntheticMedia` on `videos.insert` ("echoed in write responses, not returned by videos.list", [videos](https://developers.google.com/youtube/v3/docs/videos)), so we record what we sent |
| Instagram | Disclosure required for "photorealistic video or realistic-sounding audio that was digitally created or altered" ([Meta, 2024-02](https://about.fb.com/news/2024/02/labeling-ai-generated-images-on-facebook-instagram-and-threads/)); since 2026-12-02 unlabelled realistic AI can be made "ineligible to appear in recommendations" ([Meta labeling approach](https://about.fb.com/news/2024/04/metas-approach-to-labeling-ai-generated-content-and-manipulated-media/)) | `is_ai_generated` on the media container, "not available for carousel children" ([IG media](https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/media)); works with Instagram Login by implication, **confirm live** |
| Threads | Same Meta policy | `is_made_with_ai=true`, carousel parent only ([Threads publishing](https://developers.facebook.com/docs/threads/reference/publishing)) |
| TikTok | Creators must "label AI-generated or significantly edited content that shows realistic-looking scenes or people" ([guidelines](https://www.tiktok.com/community-guidelines/en/integrity-authenticity)) | Manual target: the "post this" card tells you to switch on TikTok's AI label. (`is_aigc` exists only on the Direct Post API we can't use, [direct post](https://developers.tiktok.com/doc/content-posting-api-reference-direct-post)) |
| Bluesky | No AI-content rule found in the [community guidelines](https://bsky.social/about/support/community-guidelines); no standard AI self-label value in the [labels spec](https://atproto.com/specs/label) **[absence unverified]** | Nothing to set; we add "(AI-assisted art)" in alt text for generated images, which is honest and costs nothing |
| X | No general AI label requirement; prohibits deceptive "misleading media" ([authenticity, archived](https://web.archive.org/web/20260101045551/https://help.x.com/en/rules-and-policies/authenticity)) | No flag exists ([create post](https://docs.x.com/x-api/posts/create-post)) |

Our rule is simpler than any single platform's: **if a piece contains
generated media, the flag is on**, wherever a flag exists. Our generated
media is stylised, so the label is arguably not required. But setting it
costs nothing, Meta's 2026-12 change punishes a wrong guess, and the
vendors' C2PA marks would trigger automatic labels anyway. Code sets the
flag from the piece's provenance, so a draft can't "forget" it, and the card
shows it. Copy written by a model but approved and edited by you is ordinary
copy, not "AI content" under any of these rules: none of them asks for a
label on text.

## 4. Architecture

### 4.1 Everything is an adapter

`publishing/registry.py` holds five kinds of plug-in, each a small Python
protocol. Adding a platform, a content type or a vendor is a new module plus
a config line, with no change to the core:

```python
class Platform(Protocol):              # youtube, bluesky, instagram, threads, x, manual
    name: str
    def capabilities(self) -> Caps: ...   # kinds, limits (chars, graphemes, images, seconds, MB),
                                         # disclosure flag name, native scheduling, inbound kinds
    def publish(self, variant, account, media) -> Published: ...
    def lookup(self, post) -> Published | None: ...       # v1's reconcile
    def metrics(self, posts) -> list[Snapshot]: ...
    def inbound(self, account, since) -> list[Inbound]: ...   # comments/mentions/DMs, cursor-based
    def reply(self, inbound, text) -> Published: ...
    def moderate(self, inbound, action) -> None: ...          # hold/hide/unhide only
    def refresh_token(self, account) -> TokenStatus: ...

class ContentType(Protocol):           # clip, still, carousel, text, thread, gen_video, voiced, ...
    def build(self, story, brand, gen) -> list[Piece]: ...
    def variants(self, piece, platforms: list[Caps]) -> list[Variant]: ...   # fit to each platform
    def checks(self) -> list[str]: ...

class Generator(Protocol):             # text, image, video, voice; one class per vendor
    kind: str
    def estimate(self, spec) -> Cost: ...                    # before any call; budget refuses here
    def generate(self, spec) -> Asset: ...                   # asset + provenance{vendor, model, cost, marks}

class Checker(Protocol):               # format, facts, ocr, faces, palette, provenance, judge, disclosure
    def check(self, piece_or_variant, brand) -> list[CheckResult]: ...

class EventSource(Protocol):           # app_store, testflight, releases, landed_announce, manual
    def poll(self, since) -> list[Event]: ...
```

How the parts fit, without a model on any outward arrow:

```
EventSource ─► router ─► Story ─► ContentType.build ─(Generator)─► Piece ─► Checkers ─► Variants
                 ▲                                                                       │
             calendar / campaigns                                     Needs you (you approve)
                                                                                         │
Platform.inbound ─► triage (Haiku, no tools) ─► Conversations ─(you)─► poster ─► Platform.publish / reply
                         └─ bug ─► proposal in the app's project                      ▲
                                                                       auto-rules (yours, narrow)
```

`Caps` is what makes cross-platform variants mechanical: a 6-slide carousel
offered to Bluesky (max 4 images) is either split into a 2-post thread or cut
to 4 slides, by the content type's rule, and the checker confirms the result
fits. A new platform declares its caps, and every content type already knows
how to fit it.

### 4.2 State, added to v1's

```
publishing/stories.json     story id -> {app, kind, event, facts, campaign, beat, created}
publishing/pieces.json      v1's, plus {story, type, provenance[], checks[], cost}
publishing/variants.json    variant id -> {piece, platform, caption, alt, flags{ai, ...}, fit_notes}
publishing/posts.json       v1's, plus {variant}; replies are posts with kind "reply" and an inbound id
publishing/inbound.json     inbound id -> {platform, account, kind (comment|mention|dm|reply),
                             author_hash, text, on_post, label, priority, draft, filed_task, state}
publishing.toml             slots per account, apps, quiet days (config, in the repo; built in phase 2)
publishing/autorules.json   your auto-rules: {account, rule, template text, on, created_by, caps}
publishing/budget.json      month -> {vendor -> spent}, per-month caps
publishing/events.json      last seen state per source, so restarts don't re-emit
```

All through `jsonstore`, all git-ignored, the state-file ignore test extended.
Inbound authors are stored as a hash plus display name only for the
dashboard; handles never enter task goals, logs or the digest. Inbound text is
kept 90 days, then trimmed to the label and the link. YouTube data keeps v1's
30-day rule (the developer policy's refresh-or-delete requirement).

### 4.3 Money guard

Every `Generator.generate` is preceded by `estimate`, and the budget refuses
if this month's spend plus the estimate would pass the cap for that vendor or
the overall cap (`PUBLISHING_MONTHLY_USD`, default $25). Spend is recorded
from the vendor's own usage figure where the API returns one, else the
estimate. A refusal makes the piece `broken: budget` with the number; raising
a cap is a `.env` change only you can make (the operator's protected list).

### 4.4 Costs per month at a realistic rate

Assumed rate: **two app accounts plus the studio**, ~10 posts a week across
them (YouTube + Bluesky from v1, Instagram + Threads later), ~40 stories a
month, ~120 variants; generated media on ~1 in 4 stories; ~300 inbound items
and ~40 approved replies a month. List prices from §1.4.

| Item | Volume | Lean (screenshots + clips, no gen video) | Ambitious (gen stills + 8 video shots) |
|---|---|---|---|
| Drafting (Sonnet 5.x, ~4K in / 1K out per story, all variants) | 40 + 40 redrafts | ~$1.60 | ~$1.60 |
| Judge + triage (Haiku 5.5, ~2K in / 0.2K out) | ~500 calls | ~$0.15 | ~$0.15 |
| Reply drafts (Sonnet, ~3K / 0.3K) | ~60 | ~$0.55 | ~$0.55 |
| Images (Nano Banana 3 at 1K, $0.034; count 2× for rejects) | 0 / 40 | $0 | ~$2.70 |
| Video shots (Veo 3.1 Fast 1080p $0.12/s × 8 s; 2× for rejects) | 0 / 8 | $0 | ~$15.40 |
| Voice (Kokoro on the mini) | any | $0 | $0 |
| Platforms (YouTube, Bluesky, Instagram, Threads APIs) | — | $0 | $0 |
| Public URL hosting for Meta (v1's option 1) | ~60 objects | ~$0 (free tier) | ~$0 |
| X, if ever enabled (30 posts no URL, 1,000 owned reads) | — | +$1.45 | +$1.45 |
| **Total** | | **~$2–4** | **~$20–22** |

Model costs are list-price equivalents. Today Silkworm's Claude use runs on
the subscription, so the drafting rows are usage of that, not a bill, unless
these calls move to an API key. The real cost, as in v1, is building it
(§5) and your attention: one card per story and the Conversations view.

### 4.5 What stays owner-only forever

These have no code path, no CLI, no operator op and no auto-rule. Tests pin
each one the way v1 pins `store.approve`'s single caller:

1. **Every outward post and every reply in words a model wrote**, approved
   item by item on the dashboard's verified owner route. No CLI or Slack
   approve, as in v1.
2. **Writing or switching on an auto-rule**, including its template text. The
   operator can't create, edit or enable one.
3. **Accounts and credentials**: creating accounts, OAuth consents, app
   passwords, Meta/Google/X developer apps, adding scopes (e.g. YouTube
   `force-ssl` for comments).
4. **Money**: budget caps, vendor sign-ups, X credits, any paid promotion or
   boosted post.
5. **Anything said to press, publishers, partners, or about money**: refunds,
   purchases, pricing. Never drafted.
6. **Blocking, banning, reporting or deleting** anyone or anything; deleting
   our own posts. (Holding spam for review and hiding are the reversible
   exceptions, under your auto-rule.)
7. **Starting a conversation**: no cold DMs, no replying to people who didn't
   address us, no outreach. Ever.
8. **Likenesses and quotes**: any real person in an image, any voice clone,
   quoting a user's words in a post.
9. **App Store In-App Events and anything in App Store Connect**: drafted, never
   submitted (it's an App Store listing, which is a release decision).
10. **Crisis and negative moments**: a pile-on, a bad review wave, an outage.
    The service pauses scheduled posts for that app (one switch, `pause app`,
    which the operator *can* flip on, because pausing only ever sends less) and
    tells you.
11. **Turning publishing on**, per account, and the first real post (v1's
    `dry_run`).

## 5. Phases

Phase 0 is v1's revised build plan (its phases 1–3, P1.1–P3.1): YouTube
Shorts and Bluesky for the studio account and Fathom, clips end to end, and
metrics. v2's content phases assume those have landed, been deployed and
posted for real. Phases 2 and 5 below did not need the poster and were built
first (2026-12-26); their drafts and inbound items wait for v1's approval and
poster to go anywhere. Each phase
below is one or more fileable implementor tasks on the silkworm project
(owner steps marked), each landing before the next is filed. Effort is in
implementor-task count, roughly half a day of agent time each plus review.

| Phase | Delivers | Tasks | Owner steps | Done when |
|---|---|---|---|---|
| **0. v1** (P1.1 built; rest planned) | Clip → approve → YouTube Shorts + Bluesky → metrics, studio + Fathom | v1 P1.1–P3.1 | v1 owner setup | A real Short and Bluesky post per account, metrics in the digest |
| **1. Story model, brand guide, text content** | Stories/variants layer over v1's store; `brand.toml`/`brand.md` with facts, voice, never-lists; `text`, `thread`, `still` (screenshot-based) types; checks 1, 2, 7, 8; YouTube `publishAt` | 3 | Write Fathom's `brand.md` (30 min; a draft is generated for you to edit) | A Fathom text thread and a screenshot still reach Needs you, a planted out-of-facts claim ("now on Android") is refused, a YouTube Short goes out by `publishAt` with the mini's poster stopped |
| **2. Release events and campaigns** (**built**, `8c24a11`) | Event sources (app-store, testflight, releases, `announce:`), router, `release` campaign, Calendar view | 3 | None | A replayed real Fathom state history (1.0.2 → live) produces the campaign's drafts once, a rejected version cancels its beats, a restart doesn't re-emit |
| **3. Generators and the money guard** | Generator protocol; image (Nano Banana, gpt-image as second), video (Vertex Veo Lite/Fast), voice (Kokoro); `carousel`, `gen_video`, `voiced` types; checks 3–6; budget | 3 | Google Cloud billing for Vertex + Gemini API key into `~/.silkworm-publish/` (20 min); set the monthly cap | A carousel and a voiced clip pass checks; planted images (misspelled text, a face, a stray logo) each fail their own check; the budget refuses at the cap |
| **4. Timing** | Snapshots at 1 h/3 h/24 h/7 d, per-account buckets with shrinkage, exploration, slot suggestions | 1 | Accept or reject suggested moves | A fixture history with a planted better hour yields the suggestion; with too few posts, "not enough posts yet" |
| **5. Inbound, triage, bug filing** (**built**, `76ac616`) | Inbound store and polling for YouTube comments, Bluesky notifications, Threads replies (and Instagram comments once phase 6 lands); triage; Conversations view; bug → proposal with dedup | 3 | Re-consent YouTube with `force-ssl` (5 min) | Real comments appear labelled; a planted injection comment can't make the triage output leave its enum; a bug comment files one proposal, a duplicate increments it, a full board holds it visibly |
| **6. Instagram + Threads** (v1 P4.1) | Meta adapters with carousels and disclosure flags, polling comments/replies | v1 P4.1 + 1 | v1's Meta setup (1 h) | A carousel and a Reel post with `is_ai_generated` checked live; comments polled |
| **7. Drafted replies** | Reply drafts on cards, approve/edit/dismiss, replies through the poster, threads-aware (`root`/`parent`, top-level-only rule on IG) | 2 | — | An approved reply posts once on each platform; an edit clears approval; a reply to a hidden IG comment is refused before the call |
| **8. Auto-rules** (optional) | Spam hold/hide and fixed-text bug acknowledgement, off by default, with Undo and digest list | 1 | Decide whether to switch any on, and write the template text | Rules can only be created on the owner route; a rule can't send model text (AST test); caps and once-per-7-days hold; Undo restores |
| **Later** | X adapter (after re-reading its automation rules live), Bluesky DMs (after confirming app-password scope), webhooks via a public relay, Instagram DMs (needs relay + Advanced Access review), TikTok Business API (if verified) | — | Several | — |

Roughly 17 implementor tasks after v1, about 3–5 weeks of queue time at the
current pace, with phases 1–3 (content) independent of 5–8 (conversation)
after phase 1. Phases 1, 2 and 5 are the high-value core: real content
variety, announcements that appear on their own, and bug reports reaching the
right project.

## Open decisions for the owner

1. **Generated media at all?** Recommendation: yes, for stills and backdrops
   in phase 3; generated *video* only as short intro beats, with the
   phase-3 budget cap at $25/month. You could also skip generators entirely and
   still get phases 1, 2, 4–7.
2. **Auto-rules (phase 8)**: recommendation: build it, keep it off, switch on
   spam-hold first after a month of reading the triage labels.
3. **Model calls on the subscription or an API key?** Recommendation:
   subscription via `claude -p` (no tools, pinned model) like today's
   summaries, unless volume makes it a usage-limit risk; the cost table
   assumes list prices either way.

## Sources and resources

Read 2026-12-25 unless marked. **[read]** = page fetched and read (directly or
via an archive copy); **[snippet]** = search excerpt only; **[recalled]** = not
read today.

Platforms: posting, formats, scheduling
- YouTube videos resource (publishAt, containsSyntheticMedia) [read] https://developers.google.com/youtube/v3/docs/videos
- YouTube posts.list (community posts pilot) [read] https://developers.google.com/youtube/data/reference/rest/v3/posts/list
- YouTube Analytics dimensions [read] https://developers.google.com/youtube/analytics/dimensions
- YouTube quota costs [read] https://developers.google.com/youtube/v3/determine_quota_cost
- Instagram content publishing (carousels, limits) [read] https://developers.facebook.com/docs/instagram-platform/content-publishing
- Instagram IG user media (is_ai_generated) [read] https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/media
- Instagram user insights (online_followers) [read] https://developers.facebook.com/docs/instagram-platform/api-reference/instagram-user/insights
- Instagram media and media insights [read] https://developers.facebook.com/docs/instagram-platform/reference/instagram-media , https://developers.facebook.com/docs/instagram-platform/reference/instagram-media/insights
- Threads posts and publishing reference (carousels, is_made_with_ai) [read] https://developers.facebook.com/docs/threads/posts , https://developers.facebook.com/docs/threads/reference/publishing
- Threads insights [read] https://developers.facebook.com/docs/threads/insights
- Bluesky lexicons: post, images embed, listNotifications [read] https://github.com/bluesky-social/atproto/tree/main/packages/api/lexicons
- X create post [read] https://docs.x.com/x-api/posts/create-post
- App Store Connect webhooks and event types [read; event descriptions unread] https://developer.apple.com/documentation/appstoreconnectapi/webhook-notifications , https://developer.apple.com/documentation/appstoreconnectapi/webhookeventtype
- App Store Connect app events (In-App Events) [read] https://developer.apple.com/documentation/appstoreconnectapi/app-events

Engagement APIs
- YouTube commentThreads.list, comments.insert, comments.setModerationStatus [read] https://developers.google.com/youtube/v3/docs/commentThreads/list , https://developers.google.com/youtube/v3/docs/comments/insert , https://developers.google.com/youtube/v3/docs/comments/setModerationStatus
- Bluesky posts guide, API directory, rate limits, developer guidelines [read, GitHub source of docs.bsky.app] https://github.com/bluesky-social/bsky-docs
- Bluesky app-password DM scope [snippet, third-party] https://atp.readthedocs.io/en/latest/dm.html
- Instagram comment moderation, IG comment, replies, webhooks setup and fields, messaging API, overview [read] https://developers.facebook.com/docs/instagram-platform/comment-moderation , https://developers.facebook.com/documentation/instagram-platform/webhooks/setup , https://developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login/messaging-api , https://developers.facebook.com/docs/instagram-platform/overview
- Threads replies and conversations, create replies, reply management, mentions, keyword search, webhooks [read] https://developers.facebook.com/docs/threads/reply-management , https://developers.facebook.com/docs/threads/threads-mentions , https://developers.facebook.com/docs/threads/webhooks
- X mentions, DM lookup and manage, pricing [read] https://docs.x.com/x-api/users/get-mentions , https://docs.x.com/x-api/direct-messages/lookup/introduction , https://docs.x.com/x-api/getting-started/pricing
- TikTok Display API, Research API [read] https://developers.tiktok.com/doc/display-api-overview , https://developers.tiktok.com/products/research-api/
- TikTok Business API comments [snippet, third-party; unverified]

Automation and AI-disclosure rules
- YouTube developer policies [read] https://developers.google.com/youtube/terms/developer-policies
- YouTube altered/synthetic content disclosure [read] https://support.google.com/youtube/answer/14328491
- Bluesky bot tutorial [read] https://atproto.com/guides/bot-tutorial ; community guidelines [read] https://bsky.social/about/support/community-guidelines ; labels spec [read] https://atproto.com/specs/label
- Meta AI labelling announcements [read] https://about.fb.com/news/2024/02/labeling-ai-generated-images-on-facebook-instagram-and-threads/ , https://about.fb.com/news/2024/04/metas-approach-to-labeling-ai-generated-content-and-manipulated-media/
- Instagram AI label help page [not readable, needs JavaScript] https://help.instagram.com/761121959519495
- Meta Developer Policies (updated 2026-12-01) and Platform Terms [read] https://developers.facebook.com/devpolicy/ , https://developers.facebook.com/terms/
- TikTok community guidelines, integrity [read] https://www.tiktok.com/community-guidelines/en/integrity-authenticity ; content sharing guidelines [read] https://developers.tiktok.com/doc/content-sharing-guidelines ; direct post API [read] https://developers.tiktok.com/doc/content-posting-api-reference-direct-post
- X automation rules [read via archive.org copy of 2026-01-11; live page 403] https://web.archive.org/web/20260111111411/https://help.x.com/en/rules-and-policies/x-automation
- X authenticity / misleading media [read via archive.org copy of 2026-01-01] https://web.archive.org/web/20260101045551/https://help.x.com/en/rules-and-policies/authenticity
- X developer policy [read] https://docs.x.com/developer-terms/policy

Generative AI vendors
- Claude API pricing [read] https://platform.claude.com/docs/en/about-claude/pricing
- Gemini API pricing, Imagen shutdown, Veo, terms [read] https://aistudio.google.com/docs/pricing , https://aistudio.google.com/docs/imagen , https://aistudio.google.com/docs/veo , https://aistudio.google.com/docs/terms
- Vertex AI generative pricing (Veo 3.1, Imagen 4) [read] https://cloud.google.com/vertex-ai/generative-ai/pricing
- OpenAI image generation guide and pricing [read] https://developers.openai.com/api/docs/guides/image-generation , https://developers.openai.com/api/docs/pricing
- OpenAI video generation (Sora 2 shutdown notice) [read] https://developers.openai.com/api/docs/guides/video-generation
- OpenAI terms and usage policies [read] https://openai.com/policies/row-terms-of-use/ , https://openai.com/policies/usage-policies/
- OpenAI C2PA [snippet] https://help.openai.com/en/articles/8912793-c2pa-in-chatgpt-images
- Black Forest Labs pricing [read] https://bfl.ai/pricing ; FLUX.1 pricing page [read, prices blank] https://docs.bfl.ai/quick_start/pricing
- Ideogram API pricing [read] https://ideogram.ai/features/api-pricing
- Runway API pricing [read] https://docs.dev.runwayml.com/guides/pricing/ ; Luma [read, credits only] https://lumalabs.ai/api/pricing
- Adobe Firefly API [read, no prices] https://developer.adobe.com/firefly-services/docs/firefly-api/ ; enterprise legal FAQ [snippet]
- ElevenLabs API pricing and terms [read] https://elevenlabs.io/pricing/api , https://elevenlabs.io/terms-of-use
- Kokoro-82M licence [read] https://huggingface.co/hexgrad/Kokoro-82M

Silkworm code this design builds on
- v1 design: `docs/publishing.md` (1a8bd38, revised 91b6a9a)
- Built from this design: `pubevents.py`, `publishing.toml`, `publishing/campaigns/release.toml` (phase 2, 8c24a11); `pubinbound.py` (phase 5, 76ac616)
- `health_probes.py` `app_store_verdict`, `testflight_verdict` (event sources); `releases.py` `release()`
- `feedback.py` (in-app feedback, read-only pattern); `inbox.py` (Needs-you kinds); `redaction.py`
- `speech_service.py` (Kokoro TTS on the mini); `jsonstore.py`; `dashowner.py` (owner-verified route)
