# Publishing: social media for the apps, without a model per post

Status: **design only, nothing built.** Written 2026-12-25 from a conversation
the same day. Platform facts were read from each platform's official docs on
2026-12-25. Every one links its source, and where a page could not be read
the doc says so. These pages change often, so re-read them before building
each adapter.

## What this is for

The owner ships small iOS apps: Fathom (live), Silk Swing, Mondays, Emberwake
and others. Each needs an audience, and short vertical video is where puzzle
and arcade games find one. Doing it by hand in a chat costs a model session
per post, and that is the cost this service removes.

**Goal:** one Silkworm service that turns each app's existing debug flags into
clips. You approve each one, and it then posts on schedule through official
APIs and reports how it did in the morning digest. The model's only job is a
few lines of caption text.

**Out of scope:** Reddit. The owner has no account, new accounts are
karma-filtered, and self-promotion from a new account gets removed. Replies,
DMs and community management are also out: they are judgement work and stay
with the owner.

### What the 2026-12-25 conversation assumed that the docs contradict

| Assumed | What the docs say today |
|---|---|
| Instagram/Threads need app review, which takes weeks | Not for your own accounts. Standard Access covers an app that "only serves your Instagram professional account", and App Review is "Not required" ([IG overview](https://developers.facebook.com/docs/instagram-platform/overview), [IG app review](https://developers.facebook.com/docs/instagram-platform/app-review)). Threads posts for anyone with a Threads Tester role ([Threads get started](https://developers.facebook.com/docs/threads/get-started)). |
| TikTok: apply for the audit and wait | A personal tool cannot pass it. "A utility tool to help upload contents to the account(s) you or your team manages. ❌" ([Content Sharing Guidelines](https://developers.tiktok.com/doc/content-sharing-guidelines)). Unaudited apps post only `SELF_ONLY` (private). |
| X posting is a paid tier | It is pay-per-use, with no subscription: $0.015 per post, $0.20 for a post containing a URL ([X pricing](https://docs.x.com/x-api/getting-started/pricing)). |
| YouTube uploads from an unaudited project are private-only | No longer. "Videos uploaded with the `videos.insert` method from unverified API projects aren't restricted to private viewing mode" ([quota and audits](https://developers.google.com/youtube/v3/guides/quota_and_compliance_audits)). |

## The shape, in one paragraph

A **recipe** in each app's repo says how to drive the app in the simulator and
cut the takes into a 1080×1920 clip. A deterministic **render job** (no model)
builds the clip, checks it, and makes a contact sheet. A **caption call**
(small model, one call per batch) writes per-platform text. The result is a
**draft**, which appears on the dashboard's Needs-you list with the video, the
contact sheet and the captions. You approve the exact bytes and text, per
platform. A **poster** thread (no model) publishes approved posts at their
scheduled slots, records the post URL, and retries what is safe to retry. A
**metrics** pass (no model) reads views, likes and follows once a day for the
digest.

```
recipe ─render→ clip ─verify→ draft ─caption→ pending ─approve(you)→ scheduled ─slot→ publishing ─→ posted ─→ metrics
                                                 │                       │                │
                                                 └─reject→ rejected      └─withdraw→      └─unknown→ reconcile
```

## Platforms: what access costs today

Platform facts were read on 2026-12-25 from the linked pages. The "by hand"
column is what only the owner can do. Times are rough; where the docs give no
time, the table says so.

### YouTube Shorts (YouTube Data API v3): **start here**

- **Shorts are ordinary uploads.** There is no Shorts flag in the API. A
  "square or vertical aspect ratio up to three minutes" is classified as a
  Short ([three-minute Shorts](https://support.google.com/youtube/answer/15424877),
  [upload Shorts](https://support.google.com/youtube/answer/12779649),
  [videos resource](https://developers.google.com/youtube/v3/docs/videos)).
  Maximum 1080p ([Shorts help](https://support.google.com/youtube/answer/10059070)).
  Titles are limited to 100 characters.
- **Quota.** Uploads have their own bucket: "`1` unit per call, with default
  limits of `100` uploads per day" ([videos.insert](https://developers.google.com/youtube/v3/docs/videos/insert)).
  `videos.list` costs 1 unit from the separate 10,000-unit daily pool, which
  resets at midnight Pacific ([quota costs](https://developers.google.com/youtube/v3/determine_quota_cost)).
  Two posts a day uses 2% of it. Old guides that quote 1,600 units per upload
  are out of date.
- **Visibility.** Public uploads need no audit within the default quota
  ([quota and audits](https://developers.google.com/youtube/v3/guides/quota_and_compliance_audits)).
  If `privacyStatus` is unset, it defaults to public. The poster always sets it
  explicitly.
- **Auth, unattended.** Uploading needs user OAuth, not a service account
  ([developer policies](https://developers.google.com/youtube/terms/developer-policies)).
  Use the authorization-code flow with `access_type=offline` for a refresh
  token ([web server flow](https://developers.google.com/identity/protocols/oauth2/web-server)).
  The trap is that an External app left in "Testing" gets refresh tokens that
  expire in **7 days** ([OAuth 2.0 overview](https://developers.google.com/identity/protocols/oauth2),
  [publishing status](https://support.google.com/cloud/answer/15549945)).
  The fix is the OAuth user type **Personal**, which "limit[s] authorization
  requests exclusively to the single Google Account that created the
  application". Such apps "do not require OAuth app verification" and "are not
  subject to the OAuth user cap or 7-day test user token expiration". It is a
  one-time choice that cannot be converted later
  ([15549945](https://support.google.com/cloud/answer/15549945),
  [13464323](https://support.google.com/cloud/answer/13464323)).
  Refresh tokens still die if they go unused for six months, if access is
  revoked, or when the 100-per-client cap evicts the oldest
  ([OAuth 2.0 overview](https://developers.google.com/identity/protocols/oauth2)).
  - **Unverified:** whether Personal mode can authorize a channel owned by a
    Brand Account managed by that Google account. Phase 1 has to check this
    live before the brand decision is final.
  - **Unverified:** whether `youtube.upload` counts as a sensitive scope. Under
    Personal mode it should not matter, but the Cloud Console shows each
    scope's category ([verification](https://support.google.com/cloud/answer/13463073)).
- **Metrics.** `videos.list part=statistics` (1 unit) gives `viewCount`,
  `likeCount` and `commentCount` ([videos resource](https://developers.google.com/youtube/v3/docs/videos)).
  Subscribers gained and engaged views come from the YouTube Analytics API,
  which needs `yt-analytics.readonly` and lags by days
  ([reports.query](https://developers.google.com/youtube/analytics/reference/reports/query),
  [metrics](https://developers.google.com/youtube/analytics/metrics)).
- **Policy points that shape the design**
  ([developer policies](https://developers.google.com/youtube/terms/developer-policies)):
  - "users must have final control over the data that will be published". The
    approval gate is how we comply.
  - Exactly one API project per API client.
  - No automated views, likes or comments without express consent. We do none
    of these.
  - Authorized data must be refreshed or deleted within 30 days. The metrics
    store keeps YouTube figures for a rolling 30 days only.
  - A privacy policy must exist. The `stryin.com` pages already do this for
    the apps. Whether a single-user tool needs one too is not stated, so add a
    line to stryin.com's policy anyway.
- **By hand (owner):**
  - The channel.
  - A Google Cloud project with the YouTube Data API enabled.
  - The OAuth consent screen set to **Personal** before creating the client
    (the setting is one-way).
  - A one-time browser consent.
  - About an hour in total, with no review wait.

### Bluesky (AT Protocol): **start here**

- **Auth.** "Single-purpose applications such as bots or command line tools may
  use password authentication", meaning an app password made in the app's
  settings ([auth](https://atproto.com/guides/auth), [SDK auth](https://atproto.com/guides/sdk-auth)).
  The poster refreshes the session (`com.atproto.server.refreshSession`)
  rather than logging in each time, because login rate limits are tighter
  ([SDK auth](https://atproto.com/guides/sdk-auth), [XRPC spec](https://atproto.com/specs/xrpc)).
  App passwords cannot change the account itself ([XRPC spec](https://atproto.com/specs/xrpc#app-passwords)).
- **Video.** Upload goes through `app.bsky.video.*`: `getUploadLimits`, then
  `startUpload`, `uploadPart` and `finishUpload`, then poll job status
  ([lexicons](https://github.com/bluesky-social/bsky/tree/main/lexicons/app/bsky/video),
  [video handling](https://atproto.com/guides/video-handling)). The embed takes
  an mp4 of up to 300 MB, plus `alt`, `aspectRatio` and optional VTT captions
  ([embed/video.json](https://github.com/bluesky-social/bsky/blob/main/lexicons/app/bsky/embed/video.json)).
  - Daily video and byte allowances are not fixed numbers. Each account gets
    them back from `getUploadLimits` (`remainingDailyVideos`,
    `remainingDailyBytes`), and the poster checks them before each upload
    ([getUploadLimits](https://github.com/bluesky-social/bsky/blob/main/lexicons/app/bsky/video/getUploadLimits.json)).
  - **Not confirmed:** the maximum duration, posting rate limits, and whether
    video needs a verified email. Bluesky's docs site served empty pages to
    the fetcher. The poster handles `VideoTooLong`, `UploadForbidden` and 429
    with `Retry-After` generically ([startUpload](https://github.com/bluesky-social/bsky/blob/main/lexicons/app/bsky/video/startUpload.json),
    [XRPC spec](https://atproto.com/specs/xrpc)). Our clips are under 30 s, so
    duration is unlikely to bite.
- **Rules.**
  - "Automated bots that post to an account on an regular interval are
    welcome". Bots should not interact with users who haven't tagged them
    ([bot tutorial](https://atproto.com/guides/bot-tutorial)).
  - The community guidelines prohibit "undisclosed commercial content" and
    inflated engagement ([guidelines](https://bsky.social/about/support/community-guidelines)).
    So the profile and posts must say plainly that these are our own games.
  - The bot self-label is for bot accounts. A studio account whose every post
    a person approved isn't one, so we don't set it.
- **Metrics.** `likeCount`, `repostCount`, `replyCount` and `quoteCount` are
  public. `viewCount` is returned only to the author "when eligible", and the
  eligibility rules aren't documented ([feed defs](https://github.com/bluesky-social/bsky/blob/main/lexicons/app/bsky/feed/defs.json)).
  Followers come from `getProfile` ([reading data](https://atproto.com/guides/reading-data)).
- **By hand:** the account and an app password, about 10 minutes.

### Instagram Reels and Threads (Meta): **second, and no review needed**

- **Account.** An Instagram **professional** (Business or Creator) account. With
  "Instagram API with Instagram Login", no Facebook Page is needed
  ([IG overview](https://developers.facebook.com/docs/instagram-platform/overview),
  [Instagram Login](https://developers.facebook.com/documentation/instagram-platform/instagram-api-with-instagram-login)).
- **Review.** For "My app is only for a business I own or manage", Standard
  Access applies and App Review is "Not required"
  ([IG app review](https://developers.facebook.com/docs/instagram-platform/app-review)).
  More generally, Meta says "If your app will only be used by app users who
  have a role on the app itself, App Review is not required"
  ([Meta app review](https://developers.facebook.com/docs/resp-plat-initiatives/individual-processes/app-review)).
  The overview warns that some features "might not work properly" without
  Advanced Access, so phase 3 starts with a live test.
- **Publishing.** `POST /<IG_ID>/media` with `media_type=REELS` and a `video_url`
  on a **public server**, then poll `status_code` until `FINISHED`, then
  `media_publish`. Containers expire after 24 hours. Resumable direct upload is
  "Only for apps that have implemented Facebook Login for Business"
  ([content publishing](https://developers.facebook.com/docs/instagram-platform/content-publishing)).
  - **Reels specs:** MP4 with the moov atom at the front, H.264, AAC audio,
    23–60 fps, 9:16 recommended, 3 s to 15 min, at most 300 MB. Captions up to
    2,200 characters and 30 hashtags
    ([IG media reference](https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-user/media)).
  - **Posts per day:** the docs disagree, giving 100 on one page and 50 on
    another. The poster reads `content_publishing_limit` live instead of
    hard-coding either
    ([content_publishing_limit](https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-user/content_publishing_limit)).
- **Tokens.** Long-lived tokens last **60 days**. They can be refreshed only
  when at least 24 hours old and not yet expired
  ([refresh_access_token](https://developers.facebook.com/docs/instagram-platform/reference/refresh_access_token)).
  An unattended refresh is therefore mandatory: if it lapses, a person has to
  make a new token.
- **Threads.** Add the Threads use case to the same Meta app, and invite the
  profile as a **Threads Tester**. Testers can grant permissions "at any time"
  with no review ([Threads get started](https://developers.facebook.com/docs/threads/get-started),
  [Threads posts](https://developers.facebook.com/docs/threads/posts)).
  - **Publishing:** `media_type=VIDEO` with a public `video_url`, then
    `threads_publish`. Text is limited to 500 characters, and there are 250
    API posts per 24 hours. Videos can be up to 5 min and 1 GB
    ([Threads overview](https://developers.facebook.com/docs/threads/overview)).
  - **Safe retry:** re-publishing an already-published container returns the
    existing post ID ([troubleshooting](https://developers.facebook.com/docs/threads/troubleshooting)).
  - **Tokens:** 60 days, refreshable when at least 24 h old. Also, "Permission
    grants are valid for 90 days", and a refresh extends the grant only for a
    **public** profile ([long-lived tokens](https://developers.facebook.com/docs/threads/get-started/long-lived-tokens)).
  - **Coming change:** "Starting March 22, 2027, only public 18+ profiles will
    be able to use the Threads API" ([Threads overview](https://developers.facebook.com/docs/threads/overview)).
    The profile must stay public.
- **Metrics.** For Reels: `views`, `likes`, `shares`, `saved` and
  `ig_reels_avg_watch_time`. Figures lag up to 48 h
  ([media insights](https://developers.facebook.com/documentation/instagram-platform/reference/instagram-media/insights)).
  - Total follower count (`active_follower_count`) is "Not available for the
    Instagram API with Instagram Login". Only daily `follower_count` gains are
    ([user insights](https://developers.facebook.com/documentation/instagram-platform/api-reference/instagram-user/insights)).
  - Threads offers per-post `views` and `likes`, plus account
    `followers_count` ([Threads insights](https://developers.facebook.com/docs/threads/insights)).
- **The public-URL requirement is the real cost here.** The mini is reachable
  only over the tailnet, and Funnel is ruled out. So each Meta post needs the
  clip at a short-lived public HTTPS URL. Two options:
  1. A bucket on the Cloudflare account the owner already has, with a
     presigned URL that expires within the hour. The object is deleted once
     the container reports `FINISHED`.
  2. Facebook Login for Business, which allows resumable direct upload but
     needs a Facebook Page and business portfolio.

  The recommendation is option 1. It is decided in phase 3, after a live
  test. (Cloudflare's presigned-URL support is not covered by this doc's
  research, so check it when building.)
- **By hand:**
  - Switch the Instagram account to professional.
  - Create a Meta developer account and app with the Instagram and Threads
    use cases.
  - Accept the Threads tester invite in Threads settings.
  - Generate the first tokens.
  - About an hour, with no review wait.

### TikTok (Content Posting API): **not via the API, export by hand instead**

- **Without the audit,** posts are `SELF_ONLY`. At most 5 users can post in 24
  h, and the account "must be set to private at the time of posting"
  ([Content Sharing Guidelines](https://developers.tiktok.com/doc/content-sharing-guidelines),
  [get started](https://developers.tiktok.com/doc/content-posting-api-get-started)).
- **The audit is closed to us by policy.** Apps "should be intended for a wide
  audience, not limited to internal groups/private use". The guidelines list
  "A utility tool to help upload contents to the account(s) you or your team
  manages" as unacceptable. App review separately says "Apps must not be for
  private or personal use" ([app review guidelines](https://developers.tiktok.com/doc/app-review-guidelines)).
- **Draft upload doesn't escape this.** The draft (inbox) flow, where you
  finish the post in the TikTok app, needs the `video.upload` scope approved
  through the same review ([upload video](https://developers.tiktok.com/doc/content-posting-api-reference-upload-video)).
- **The sandbox** allows up to 10 owned accounts but "does not offer access to
  Content Posting API for public videos" ([sandbox](https://developers.tiktok.com/doc/add-a-sandbox)).
- **Decision: don't apply.** It would mean building and maintaining a public
  website and a fake multi-user product to get through a review that
  explicitly excludes this use. Lying in an app review is a ToS risk to the
  owner's account.
- **Instead,** TikTok is a **manual** target. An approved TikTok post becomes a
  "post this" card with a download link for the mp4 and a Copy button for the
  caption. You post from your phone (adding trending audio there, which no API
  allows anyway), then paste the URL back and the card closes. Silkworm still
  schedules, reminds and tracks it. Metrics need `video.list` and
  `user.info.stats` scopes on an approved app, so TikTok numbers are entered
  by hand or not tracked ([video list](https://developers.tiktok.com/doc/tiktok-api-v2-video-list),
  [user info](https://developers.tiktok.com/doc/tiktok-api-v2-get-user-info)).
  - If TikTok ever opens a personal-use path, an adapter slots in. Its tokens
    rotate on every refresh, with refresh tokens lasting 180 days
    ([token management](https://developers.tiktok.com/doc/oauth-user-access-token-management)).
    That is exactly the case the atomic save below exists for.

### X (API v2): **later, if at all**

- **Pricing.** "pay-per-usage… No subscriptions": prepaid credits in the
  Developer Console ([pricing](https://docs.x.com/x-api/getting-started/pricing)).
  - "Post: Create" costs **$0.015**, and "Post: Create (with URL)" costs
    **$0.20**. Put the App Store link in the profile, not the post.
  - Reading your own data costs $0.001 per resource as an "Owned Read".
  - "Prices are subject to change." Thirty posts a month is about $0.45.
- **Video.** Chunked `POST /2/media/upload/initialize`, then `append` and
  `finalize`, then poll status, then `POST /2/tweets`. The default account
  limit is 20 min and 512 MB ([chunked upload](https://docs.x.com/x-api/media/quickstart/media-upload-chunked)).
- **Auth.** New apps must use OAuth 2.0 with PKCE plus `offline.access`. OAuth
  1.0a "is disabled for newly created apps" and retires on 2027-03-31
  ([authentication](https://docs.x.com/resources/fundamentals/authentication)).
  The docs don't state the refresh-token lifetime.
- **Rate limits.** 100 posts per 15 minutes per user
  ([rate limits](https://docs.x.com/x-api/fundamentals/rate-limits)).
- **Automation rules: not read.** help.x.com returned 403 and the developer
  policy returned 402 to the fetcher. Read them by hand before building an X
  adapter.
- **By hand:** a developer account, buying credits (at least the first
  purchase), and app setup. About 30 minutes, plus a card on file.
- **Why later:** it costs a little money every post, and its rules couldn't be
  read today.

## Inside Silkworm

### Why drafts are not task records

The brief proposed reusing the proposed → accept task flow. The design keeps
the **board, the inbox, the approval semantics and the digest**, but drafts and
posts get **their own store**, not `tasks.json`. Three reasons:

1. **Accepting a task queues a model run.** `proposed → queued` is claimed by
   the task worker, which starts a Claude session (tasks.py `TRANSITIONS`, the
   runner in bot.py). A post must never be one, and special-casing a "post"
   role in the runner would put the very path we want impossible one `if`
   away from happening.
2. **Task actions are open to the operator under a grant.** Accept, dismiss
   and land are things the operator can do on your word
   (operator_role.Grants). Publishing must not be reachable from any model
   turn, grant or no grant.
3. **The inbox already merges non-task items.** The operator's ops plan and
   health decisions are cards with their own actions in inbox.py (`plan_item`,
   `decision_items`). Posts become one more kind, `post`, beside them.

### Modules

| Module | What it does | Model? |
|---|---|---|
| `publishing/store.py` | `Pieces` (rendered clips) and `Posts` (one per platform and account) over `jsonstore`, the state machine, and approval hashing. Pure, testable without a network. | no |
| `publishing/recipes.py` | Reads `.silkworm/clips.toml` from a project repo and validates it. | no |
| `publishing/render.py` | Runs a recipe: build, simulator takes, compose, verify, contact sheet. A subprocess job under the machine-wide simulator lock, like verify.py's suites. | no |
| `tools/clips/*.swift` | `record`, `compose`, `frames` and `check`, generalized from Fathom's `marketing/tools`. AVFoundation only (no ffmpeg on the mini), with Vision for OCR. | no |
| `publishing/captions.py` | One small-model call per piece: per-platform title and caption as JSON. Lengths and hashtags are checked in code. | **yes, the only place** |
| `publishing/adapters/{youtube,bluesky,instagram,threads,x,manual}.py` | `upload(post, media) -> (platform_id, url)`, `lookup(post)` for reconciling, `metrics(ids)`, `refresh_token()`. Every network call goes through an injected HTTP callable, like health.py's `gh`. | no |
| `publishing/poster.py` | The scheduler loop: due posts → adapter, with retry and backoff, the in-flight marker, and reconcile. Started with `daemons.start(_publish_scheduler, "publish", forever=PUBLISHING_ENABLED)`. | no |
| `publishing/metrics.py` | A daily pass before `DIGEST_AT`. Stores snapshots and hands `digest.py` a "Social" block. | no |
| health probe `publishing` | In health_probes.py: token time left, the last refresh result, and stuck or failed posts. | no |

### State files

These live under the bot's state directory beside `tasks.json`, all saved with
`jsonstore.save` (temp file, `os.replace`, `.prev` backup). The dashboard reads
them with `repair=False`. Each new path is added to `.gitignore`, and the
existing state-file ignore test is extended to cover it.

```
publishing/pieces.json      piece id -> {project, recipe, variant, media: {path, sha256, bytes,
                            duration, w, h}, contact_sheet, verify: {ok, checks[]}, rendered_at}
publishing/posts.json       post id -> {piece, platform, account, state, caption, title,
                            approval: {hash, by, via, device, at}, slot_at, attempts,
                            retry_at, inflight_at, platform_id, url, error, events[]}
publishing/accounts.json    non-secret: {platform, account, handle, enabled, slots, daily_cap,
                            token_expires_at, last_refresh_ok}
publishing/metrics.json     post id -> [{at, views, likes, ...}] (YouTube rows trimmed at 30 days)
publishing/media/<piece>/   clip.mp4, contact.png, takes/ (raw takes deleted after compose)
```

Media retention follows artifacts.py: a posted piece's mp4 is pruned 30 days
after its last post, because the platforms hold the copy. Unposted pieces are
never pruned by age.

### Credentials

Credentials live outside every repo, in the `~/.cloudflare/config.env` and
`~/.appstoreconnect/` pattern:

```
~/.social/                    mode 700
  youtube-client.json         OAuth client (Personal), mode 600
  youtube-token.json          refresh token, mode 600
  bluesky.env                 BLUESKY_HANDLE, BLUESKY_APP_PASSWORD
  meta.env                    app id + secret
  instagram-token.json        long-lived token + expires_at, rewritten on refresh
  threads-token.json          same
  x.env / x-token.json        only if X is enabled
```

- Token files that rotate are written atomically (temp file plus `os.replace`,
  mode 600). The new token is on disk **before** it is used. A rotating
  refresh token that is used but never saved is the TikTok failure mode, and
  the same discipline is free for everyone.
- Nothing returns a token. `silkworm social status` and the health probe
  report only "set / expires in N days / last refresh ok", following
  credentials.py.
- The owner enters secrets by placing files on the mini (AirDrop, scp or a
  terminal). They are never pasted into chat or Slack.
- The one-time consent flows run as `silkworm social connect <platform>` from
  the owner's own terminal session, through Screen Sharing on the mini. The
  command prints the consent URL and catches the loopback redirect.

### How a post moves

```
Piece:  rendering → rendered ─verify fail→ broken (Needs you: "recipe a broke: frame 7 shows the debug log")
                     └ verify ok → captioned

Post:   pending ──approve(you)──→ scheduled ──slot_at≤now──→ publishing ──ok──→ posted
          │  └─reject→ rejected      │  └─withdraw(you)→ withdrawn   │   ├─retryable→ scheduled (retry_at, backoff)
          │                          │                               │   ├─auth/permanent→ failed (Needs you)
          └─edit→ pending (approval  └─approval older than 14 d,     │   └─no answer→ unknown ─reconcile→ posted | scheduled
             cleared)                   not yet posted → pending                                  (never blind-retried)
```

- **Pending.** One post per enabled account the recipe targets. Captions are
  editable. Nothing here can move without you.
- **Approve** stores `approval.hash = sha256(media sha256 ‖ platform ‖ account ‖
  title ‖ caption ‖ visibility)` and who, through which verified channel, and
  when. Any edit to the caption or the file clears it.
- **Scheduled.** `slot_at` is the account's next free slot (for example
  Shorts at 17:00 local, at most one a day). The owner can pin a time instead.
- **Publishing.** `inflight_at` is saved **before** the first network call.
  The poster then:
  1. recomputes the file's sha256 and the approval hash, and refuses on any
     mismatch;
  2. checks the global and per-account switches;
  3. checks the per-account daily cap and the live platform quota
     (`content_publishing_limit`, `getUploadLimits`);
  4. only then uploads.
- **Unknown.** The request went out but no answer came back: a restart mid-call
  or a timeout after the body was sent. The next pass calls `adapter.lookup`.
  That lists the account's recent posts and matches on a marker stored on the
  post, such as the YouTube video description footer id, a Bluesky record
  rkey chosen up front, or a Threads container id. It moves the post to
  `posted` if found and `scheduled` if not.
  - This is the only defence against double-posting where an API has no
    idempotency key. A startup sweep runs it for anything left `publishing`,
    which is the same lesson as clear_interrupted_landings.
- **Retry policy.** Network errors, 429s and 5xx responses back off on
  `retry_at` (1 m, 5 m, 30 m, 2 h), up to 5 attempts. Auth errors, policy
  rejections and 4xx responses other than 429 go straight to `failed` on
  Needs you, with the platform's own error text. A failure on one account
  never blocks another account's post of the same piece.

### Scheduling: the defer machinery's primitive, not its wake-up

`silkworm defer` wakes a **Claude session**, which costs tokens every time, so
posting must not ride on it. What it shares with defer is the primitive
underneath: a durable record carrying a due time (`retry_at` / `slot_at`), a
daemon that wakes, takes what is due and acts, and catch-up after a restart
(digest.py `due()` / `Schedule`). `_publish_scheduler` is a sibling of
`_digest_scheduler` and `_health_scheduler`:

- It polls every 60 s. A post whose slot passed while the bot was down goes
  out on return, unless more than 6 h late. In that case it goes back to the
  next slot, so a morning post doesn't appear at midnight.
- It holds no queue slot and no worker, so a long task run never delays a
  post, and a post never waits on the review lane.
- `drain.busy` counts an in-flight publish, the same treatment releases got.
  A deploy waits for it rather than cutting it off and leaving `unknown` for
  the reconcile path.

Rendering is scheduled the same way, as `_clip_scheduler`, weekly per recipe
(for example Sunday 10:00). It takes the machine-wide simulator lock, renders
and verifies, makes one caption call per piece, and sends one push
notification: "3 Fathom clips ready to review". There is one notification per
batch, never one per draft.

### Board, dashboard, digest

- **Inbox (Needs you).** A new kind `post` in the `decide` section, one card
  per piece:
  - the clip in an inline player (the dashboard's existing video poster and
    range-serving), the contact sheet, and the verify result;
  - per-platform caption fields with a checkbox each;
  - buttons **Approve selected**, **Edit**, **Reject** and **Later**
    (snoozes.py).
  - The badge counts pieces, not posts. Pieces with failed posts show as
    `failed` cards, and manual-target posts (TikTok) as `do` cards with
    **Download**, **Copy caption** and **Paste URL**.
- **A "Posts" view** for the history: scheduled (timeline by account), posted
  (URL, 24 h, 7 d and 30 d figures), rejected. It is read-only except
  **Withdraw** on scheduled posts. It is added to `bin/dashshots` and checked
  at 375 and 1280 widths like every dashboard view.
- **Slack board.** One line: "Posts: 3 waiting for review, next out 17:00
  (Shorts)". There is no approve button in Slack. Approval needs the video in
  front of you, and see the gate below.
- **Digest.** A deterministic "Social" block: yesterday's posts with links,
  views and likes per post over 24 h and 7 d, follower change per account,
  failures, and tokens within 14 days of expiry.

## Publishing is impossible without your approval

This rests on structure, not good behaviour:

1. **There is one way in to approval: the dashboard's
   `POST /publishing/approve`, and it requires `dashowner.verify`.** The
   request must come through `tailscale serve` with your Tailscale login,
   from a tailnet peer that isn't the mini, and Tailscale itself names you.
   The TCP connection must be opened by root's tailscaled.
   - Agents run on the mini as the user, so they fail every one of those
     checks (dashowner.py). There is **no CLI approve** and no Slack approve.
   - The operator gets no op for it: ops.py's registry has no entry, and
     operator_role refuses it by name.
   - A test asserts that `store.approve` has exactly one caller and that no
     `ops.py` entry or `bot.py` command reaches it. This is the
     single-construction-path AST test pattern.
2. **Approval binds content.** The poster recomputes the hash from the bytes
   on disk and the text in the record. An edit after approval, a re-render
   overwriting the file, or a model rewriting the caption each mean no post.
3. **The poster has no model in it, and no model can call it.** `silkworm
   social` from a turn can list, render and caption. It can create pending
   drafts and nothing else. `SILKWORM_TASK_ID` being set refuses everything
   else, and the bot checks the same thing again server-side.
4. **Three switches, all off by default.**
   - `PUBLISHING_ENABLED` in `.env`: without it the poster thread doesn't
     start.
   - `accounts.json` `enabled` per account.
   - `dry_run` per account, on by default for a new account. The poster logs
     what it would send and moves the post to `posted (dry run)`. The first
     real post on each account is a deliberate flip of that switch.
   - None of the three can be changed by the operator. The `.env` key and
     `accounts.json` are on the operator's protected list.
5. **Caps independent of approvals.** Per account, at most `daily_cap` posts
   per local day (default 1, at most 3) and a minimum gap of 4 h between
   posts. Fifty approvals in a burst still drip out at the cap, so an
   approval mistake can't become a spam burst.
6. **Approvals go stale.** A post not out within 14 days goes back to pending.
   "I approved that in July" is not approval of it now.

The word "publish" already means "push after landing" (the project `publish`
setting, guarded by `!approve publish`) and "mock publish" (the Playground).
To keep a guard from matching the wrong thing, the code and commands say
**social** (`silkworm social …`, `PUBLISHING_ENABLED` aside). The operator's
existing publish guard is untouched.

## Clip recipes

### How a recipe plugs in

Each app describes its clips in its own repo, versioned with the code it
films, like `.silkworm/release.toml`:

```toml
# ~/workspace/fathom/.silkworm/clips.toml
[app]
bundle    = "com.stryin.fathom"
scheme    = "Fathom"            # Debug build; DebugArgs is empty in Release
device    = "iPhone 17 Pro"     # Silkworm's own named sim, created if missing, by UDID
status_bar = { time = "9:41", battery = 100 }
store_url = "https://apps.apple.com/us/app/fathom-logic-puzzle-game/id6818993851"
audio     = "app"               # mux the app's own synthesized sounds, or "none"

[recipes.rules]
describe = "The rules, told by sonar: slow-motion pings, then an autoplayed solve"
takes = [
  { name = "ping", seconds = 9,  flags = ["-level", "{level}", "-taught", "-pingAll", "-slowEffects"] },
  { name = "auto", seconds = 14, flags = ["-level", "{level}", "-taught", "-autoplay", "-slowEffects", "-eventlog"] },
]
cut = [
  { take = "ping", from = 1.2, to = 7.5 },
  { take = "auto", from = "event:level_start", to = "event:win_card+2.0" },
]
burn = [  # on-screen text, fixed per recipe; written by a person, not the model
  { text = "Each number = steps to the nearest treasure", at = [0, 3] },
  { text = "Fathom · free on the App Store", at = [-3, 0] },
]
variants = { level = { pick = "1..12", seen = "never_repeat" } }
platforms = ["youtube", "bluesky", "instagram", "threads", "tiktok"]
brief = """Endless logic puzzle. One treasure per row and column; each number is the
distance to the nearest treasure. Same levels for everyone. Free, iPhone only."""
```

Notes on the recipe format:

- **Flags.** Recipes use the app's real debug flags. For Fathom (the `DebugArgs`
  checks in `Fathom/Views/*.swift`) these are `-level`, `-autoplay`, `-look`,
  `-pingAll`, `-slowEffects`, `-market`, `-shelf`, `-shelfEnd`, `-coins`,
  `-taught`, `-resetProgress` and `-eventlog`.
- **Variants.** These keep each render fresh. Fathom's levels are
  deterministic, so "level N" is a different puzzle each week, and `seen`
  stops a level being posted twice.
- **Event cuts.** `event:` cuts use the app's `-eventlog` timestamps, not fixed
  seconds. Fixed trims break the first time a level takes longer to solve.
  An app without an event log uses seconds.
- **Audio.** `simctl recordVideo` captures no audio, and Instagram's spec
  expects an AAC track. So `audio = "app"` has the composer mux the app's own
  sound effects, rendered offline from the same generator the app uses, on
  the event timeline. `none` adds a silent AAC track. No third-party music is
  ever used: the APIs offer no licensed library, and trending sounds are a
  TikTok-in-the-app thing, which is the manual path anyway.
- **Captions vs on-screen text.** `burn` text is human-written per recipe.
  The model writes only the post captions.

The tooling already exists in prototype. Fathom's `marketing/tools/`
(`record.sh`, `compose.swift`, `frames.swift`, `specs/*.json`) produced the
three clips in `marketing/`, 1080×1920 H.264 with burned-in captions. It is
**untracked** in the fathom repo today. Phase 1 commits it there, and phase 2
generalizes it into Silkworm's `tools/clips/`, so apps supply only a TOML
file.

Other apps join by adding `clips.toml`. Silk Swing and Emberwake already have
`-autoplay` bots, and Mondays has debug mock-data screens. No Silkworm change
is needed per app.

### How a recipe is verified

Render verification is deterministic. It runs on every render, and a fail
makes the piece `broken`, never `pending`:

1. **Container.** 1080×1920, H.264, AAC present, 8–60 s, under every target
   platform's size limit, moov atom at the front (Instagram requires it).
2. **Real content.** 16 frames sampled evenly. Each must have luminance
   variance above a floor (not black, white or a splash), and no two
   consecutive samples may be near-identical over more than 40% of the clip
   (not frozen). Frame 0 must not be the launch screen.
3. **No debug UI.** OCR (Vision) on the samples against a deny list: "DEBUG",
   any recipe flag text, "events.txt", "Simulator", Xcode or console text, and
   any test-ad label ("Test Ad", which AdMob debug builds show). The status
   bar must read the overridden 9:41. Recipes can add app-specific strings.
4. **Matches its approved reference.** The first render of each recipe is
   approved once, as a recipe, through the same dashboard gate. Its contact
   sheet becomes the reference. Later renders compare each sample by
   perceptual hash to the reference's layout (not pixels, since the level
   differs) and flag drift: a moved HUD, an unexpected modal, a missing burned
   caption.
5. **A person sees it anyway.** The contact sheet sits on the approval card.

Checks 2–4 are mutation-tested against planted bad clips: a black clip, a
frozen clip, one with a debug overlay, one with a test-ad banner.

## Cost

| Step | Model | Tokens / money |
|---|---|---|
| Render, verify, contact sheet | none | Mini CPU, about 2–4 min of simulator per piece |
| Captions | small model, one call per piece covering all platforms | About 2–3k tokens in (brief, recipe description, platform limits, last 10 captions for variety), about 0.5k out. At 3 pieces a week, roughly 10k tokens a week. |
| Approval | none | Your attention: one card per piece |
| Posting, retries, reconcile, token refresh | none | YouTube, Bluesky, Instagram and Threads: $0. X if enabled: $0.015/post. Optional object storage for Meta: within any free tier at this volume. |
| Metrics, digest block | none | YouTube about 10 quota units a day. X Owned Reads about $0.001 each. |
| Building it | Silkworm tasks | The real token cost: roughly 10 implementor tasks, each reviewed (below) |

- **Where the model is used:** caption text, and nothing else. The caption call
  runs with no tools, structured JSON out, and code-checked lengths:
  - YouTube title ≤ 100;
  - Threads ≤ 500;
  - Instagram ≤ 2,200 characters and ≤ 30 hashtags.
- **Fallback.** If the call fails or the output fails validation, the piece
  falls back to the recipe's hand-written default caption. It is never
  retried in a loop.
- **Model choice.** The cheapest current Claude model (Haiku-class), with the
  model id pinned in config, not an alias.
- **Optional.** A recipe can set `captions = "fixed"` and use no model at all.

## Risks

| Risk | What stops it |
|---|---|
| Accidental publishing | The approval gate above: one verified entry point, content-bound hashes, three off-by-default switches, `dry_run` per new account, a daily cap, and approvals that expire. Tests pin the single caller. |
| Double posting after a crash or timeout | `inflight_at` saved before the call. `unknown` is reconciled by `lookup`, never blind-retried. The startup sweep handles it, and deploy drains wait on in-flight posts. |
| A token expires unattended | YouTube Personal mode has no 7-day expiry; the token dies only after 6 months unused, which daily metrics calls prevent. Instagram and Threads refresh weekly, well inside 60 days; the 90-day Threads grant needs a public profile. Bluesky refreshes its session. The health probe warns at 14 days and fails at 3, or on any refresh error. A failed refresh pauses that account's posts (they stay `scheduled`, shown on the card), never discards them. |
| Platform spam rules | At most one post a day per account by default, human-approved, varied content (variants plus `seen`), no automated likes, follows, replies or comments, and promotional nature disclosed in the profile and copy (Bluesky's "undisclosed commercial content" rule, YouTube developer policy III.I). No identical caption across platforms on the same day. |
| ToS of the API programs | No TikTok audit attempt (personal tools excluded). One YouTube API project for this one client. YouTube statistics trimmed at 30 days. X automation rules read by hand before any X adapter is built. |
| Rate limits and quotas | Live quota reads (`content_publishing_limit`, `getUploadLimits`), 429/`Retry-After` handled per adapter. Our volume is 1–2% of any documented cap. |
| Rules change | Platform facts here are dated. Each adapter's tests use recorded real responses (scrubbed). The health probe surfaces new error codes as `fail` with the platform's own text. The Threads 2027-03-22 change is already noted. |
| Debug UI or a test ad leaks into a clip | Verify checks 3 and 4, plus the contact sheet on the card. |
| Simulator contention with other projects' tests | Silkworm's own named simulator, selected by UDID, under the machine-wide simulator lock. Rendering never runs `simctl shutdown all`. |
| Disk | Raw takes are deleted after compose. Posted media is pruned at 30 days. A piece is about 30 MB. |
| Brand risk from a bad caption | Captions are editable on the card, and an edit clears the approval. Model output is validated and has a human-written fallback. |

## Open decisions

### 1. One studio brand ("stryin") or an account per app

**Recommendation: one studio account per platform, `stryin`**, with each app
named in every post. Spin off an app-specific account only once that app has
clearly outgrown it, which could be a later decision.

- **Setup scales with accounts.** Per-app accounts multiply the hand setup:
  five apps × four platforms is twenty accounts, OAuth grants, tokens to keep
  alive and health rows. Some setups are fixed to one identity, notably
  YouTube Personal mode's single Google account.
- **Followers compound.** Someone who follows for Fathom is shown Silk Swing.
  Per-app accounts each start at zero, and an app with no new clip this month
  leaves its account dead.
- **Reach doesn't suffer.** Shorts, Reels and TikTok distribute by content, not
  follower count, so a studio account costs little discovery. The
  documentation cost is one line in each profile.
- **Against it:** a mixed feed is less coherent for someone who only likes one
  game, and an app sold later can't take its account with it. Neither matters
  at today's size.
- **To verify in phase 1:** that a YouTube **Brand Account** channel named
  stryin can be authorized under Personal mode. If not, use the owner's
  personal channel renamed, or an External app moved to Production. The
  second option brings back the verification question.

### 2. Which platforms first

**Recommendation: YouTube Shorts and Bluesky in phase 2, Instagram Reels and
Threads in phase 3 (no review needed, so not "apply in parallel"), TikTok as a
manual-export target from phase 2, and X deferred.**

This changes the earlier lean in two places:

- **Meta moves from "apply and wait" to simply "build third".** Standard
  Access with no review covers your own accounts. Its only real extra is the
  public-URL hosting step.
- **TikTok moves from "apply in parallel" to "post by hand from an approved
  card".** The audit excludes this use by name, and a draft upload needs the
  same review.

X costs money per post and its automation rules couldn't be read today. Revisit
after three months of numbers show whether Shorts and Reels are working.

## Build plan

Each item below can be filed as its own task with this text as its goal. They
are ordered: each lands, is deployed and works before the next is filed (no
stacking). "Owner" items are yours. The rest are implementor tasks on the
silkworm project unless they say fathom.

**0. Owner setup, in parallel with tasks 1–4.** These are not tasks:

- (a) Decide the two open questions above.
- (b) Create `stryin` on YouTube (Brand Account if possible) and Bluesky. About
  20 min.
- (c) Create a Google Cloud project, enable the YouTube Data API v3, set the
  consent screen user type to **Personal**, create an OAuth client and put its
  JSON in `~/.social/`. About 30 min.
- (d) Create a Bluesky app password into `~/.social/bluesky.env`. About 5 min.
- (e) Later, for phase 3: an Instagram professional account and a Threads
  profile (public), a Meta developer app with the Instagram and Threads use
  cases, and accepting the Threads tester invite. About 1 h.
- (f) Add a line about the posting tool to stryin.com's privacy page.

**1. fathom: commit the clip prototype.** Commit `marketing/tools/` (scripts
and specs), not the raw takes, which are gitignored. Add `-eventlog` events
for level start and win.
*Done when:* tools and specs are on main, `.gitignore` covers `marketing/raw/`
and the mp4s, and a debug run with `-eventlog -autoplay` writes `level_start`
and `win_card` lines with timestamps.

**2. Clip toolchain in Silkworm.** Add `tools/clips/` (record, compose with
event cuts and audio mux, frames) and `publishing/recipes.py` plus
`render.py`, with the `clips.toml` schema and validation. Use Silkworm's own
simulator by UDID, under the machine-wide simulator lock. Add a Fathom
`.silkworm/clips.toml` with recipes `rules`, `deep_solve` and `looks`
(matching clips a, b and c).
*Done when:* `silkworm social render fathom rules` produces a 1080×1920 mp4
with an AAC track and a contact sheet. The sheet is visually checked, and the
output lands in a scratch directory. The tests cover schema errors and the
simulator lock.

**3. Render verifier.** Add `tools/clips/check.swift` (container, variance,
frozen-frame and OCR deny-list checks) and reference-layout comparison.
*Done when:* the four planted bad clips (black, frozen, debug overlay, test-ad
banner) each fail their own check. The three real Fathom renders pass.
Removing each check makes its planted clip pass, which is the mutation check.

**4. Store and state machine.** Add `publishing/store.py` (pieces, posts,
accounts on jsonstore), transitions, approval hashing, staleness, daily caps,
and the 30-day YouTube metrics trim. No network.
*Done when:* tests cover every transition, including refusals:
- an edit clears approval;
- a hash mismatch refuses;
- the cap and the 4 h gap hold;
- stale approval goes back to pending;
- a restart while `publishing` goes to `unknown`.

Also: the new paths are git-ignored, and the AST test shows `store.approve`
has one caller.

**5. Dashboard: the post card, the Posts view and the approval gate.** Add an
inbox kind `post`, `POST /publishing/approve|reject|edit|withdraw` behind
`dashowner.verify` plus the cross-site checks, and the Posts view.
*Done when:*
- Approving from the dashboard as the owner records `approval` with the
  device.
- The same request from loopback, from an agent-shaped connection, or with
  `SILKWORM_TASK_ID` set is refused (tests drive the real route).
- `bin/dashshots` shots at 375 and 1280 are viewed.

**6. Captions.** Add `publishing/captions.py`: one structured call per piece,
with the model id pinned, code-checked lengths and fallback to the recipe's
default caption.
*Done when:* a Fathom piece gets valid per-platform captions. A forced model
failure and a too-long output both produce the fallback, and no retry loop
exists. The token count per call is logged.

**7. Bluesky adapter and the poster.** Add `adapters/bluesky.py` (session
refresh, `getUploadLimits`, multipart upload, post with embed, `lookup` by
pre-chosen rkey, metrics), `poster.py` with `_publish_scheduler`, the startup
reconcile sweep, the `drain.busy` hook, `PUBLISHING_ENABLED`, and the
`publishing` health probe.
*Done when:*
- A dry-run post moves pending → scheduled → posted (dry run).
- One real post goes out after the owner approves it and flips `dry_run`
  off, and its URL is stored.
- A simulated timeout ends in `unknown`, then reconciles to `posted` without
  a second post.

**8. YouTube adapter and `social connect`.** Add `adapters/youtube.py`
(resumable `videos.insert` with explicit `privacyStatus`, a marker in the
description for `lookup`, `videos.list` metrics) and `silkworm social connect
youtube` (loopback consent, token saved mode 600, never printed).
*Done when:* a Short posts publicly after approval, and the health probe shows
the token as ok. A revoked token produces `failed` with Google's error and
pauses the account's other posts.

**9. Metrics and digest.** Add `publishing/metrics.py` as a daily pass before
`DIGEST_AT`, and a "Social" block in digest.py.
*Done when:* the digest shows yesterday's posts with 24 h and 7 d views and
likes, and follower change per account, from a fixture store. A missing
metric shows as "not reported", not 0.

**10. Instagram Reels and Threads.** Settle the hosting option with a live
test (presigned object store vs Facebook Login for Business). Then add
`adapters/instagram.py` and `threads.py` (container, poll, publish,
`content_publishing_limit`, `threads_publishing_limit`) and a weekly token
refresher with atomic rotation.
*Done when:*
- One Reel and one Threads video post after approval.
- The hosted object is gone afterwards.
- A refresh run rewrites both token files and the probe shows the new expiry.
- A token less than 24 h old is not refreshed.

**11. Weekly renders and the TikTok manual card.** Add `_clip_scheduler`
(weekly per recipe, one push per batch) and the `manual` adapter (download,
copy caption, paste URL to close).
*Done when:* a Sunday render produces pending pieces and exactly one
notification, and a TikTok card closes on a pasted URL.

**12. Second app.** Write a `clips.toml` for Silk Swing or Mondays, with no
Silkworm code change.
*Done when:* it renders, verifies and reaches a pending card.

Later, not filed: an X adapter (after reading its automation rules) and
TikTok via API if TikTok ever allows personal tools.
