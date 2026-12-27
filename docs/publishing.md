# Publishing: social media for the apps, without a model per post

Status: **design only, nothing built.** Written 2026-12-25 from a conversation
the same day, and revised the same day with the owner's two decisions:
**both a studio brand and per-app accounts**, and **YouTube Shorts and Bluesky
first** (see [Decided](#decided-2026-12-25)). Platform facts were read from
each platform's official docs on 2026-12-25. Every one links its source, and
where a page could not be read the doc says so. These pages change often, so
re-read them before building each adapter.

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
contact sheet and the captions. A draft targets one or more **accounts** (the
app's own, the `stryin` studio account, or both), and becomes one **post per
target account**. You approve the exact bytes and text of each post on its
own; approving one target never publishes another. A **poster** thread (no model) publishes approved posts at their
scheduled slots, records the post URL, and retries what is safe to retry. A
**metrics** pass (no model) reads views, likes and follows once a day for the
digest.

```
recipe ─render→ clip ─verify→ draft ─caption→ pending ─approve(you)→ scheduled ─slot→ publishing ─→ posted ─→ metrics
                                                 │                       │                │
                                                 └─reject→ rejected      └─withdraw→      └─unknown→ reconcile
```

## Phase 1 platforms

YouTube Shorts and Bluesky are built first (decided 2026-12-25). Instagram
Reels and Threads, TikTok (manual export) and X are later phases; their
research is kept below so those phases start from it.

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
  limits of `100` uploads per day and `100` per minute **per project**"
  ([videos.insert](https://developers.google.com/youtube/v3/docs/videos/insert)).
  The bucket is shared by every channel the project uploads to; no
  per-channel limit is documented there.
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
  - **Unverified, and now load-bearing:** whether Personal mode can authorize
    a channel owned by a Brand Account that the creating Google account
    manages. Two accounts (studio and Fathom) means at least one Brand Account
    channel, because a Google account has one personal channel and each Brand
    Account holds one channel ("If the Brand Account already has a channel,
    you can't create a new one", [create a channel](https://support.google.com/youtube/answer/1646861)).
    The Personal-mode text says only "the single Google Account that created
    the application", and any other account gets `client_user_mismatch`. The
    one Brand Account sentence on the page is about **Testing** mode ("A Brand
    Account may authorize scopes … if a specified test user manages the Brand
    Account"), which hints that Google treats a Brand Account as a separate
    identity ([15549945](https://support.google.com/cloud/answer/15549945)).
    Community reports also show the consent picker sometimes omits Brand
    Account channels ([Google dev forum](https://discuss.google.dev/t/google-oauth-returns-the-wrong-youtube-channel-despite-correct-default-channel-settings/421106)).
    Task P1.1 tests this live before anything else, because the Personal
    setting is one-way. The fallback is below.
  - **Fallback if Personal refuses a Brand Account:** an **External** app moved
    to **Production** without verification. Google lets "you and your limited
    number of users … continue using the app without going through
    verification" (users click through the "unverified app" screen), with a
    lifetime cap of 100 new users ([13464323](https://support.google.com/cloud/answer/13464323),
    [unverified apps](https://support.google.com/cloud/answer/7454865)). The
    7-day expiry applies to **Testing** status only ([15549945](https://support.google.com/cloud/answer/15549945)),
    so Production tokens last. Whether `youtube.upload` is a sensitive scope
    (which would show the warning) was not stated on the pages read. Because
    the developer policies require "exactly one (1) API Project for that API
    Client" ([developer policies](https://developers.google.com/youtube/terms/developer-policies)),
    the Personal project is deleted if this fallback is used, not kept beside
    it.
  - **One client, one project, one token per channel.** Each channel is
    authorized separately, giving one refresh token per account, all under the
    same OAuth client. `channels.list mine=true` returns "the authenticated
    user's YouTube channel" ([authentication](https://developers.google.com/youtube/v3/guides/authentication)),
    so `connect` records the channel id it got and the poster refuses to
    upload if a token's channel ever differs from its account record. Google
    caps refresh tokens per client and user, and extra grants make "older
    refresh tokens … stop working" (same page), so `connect` is run once per
    channel, not repeatedly.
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
- **By hand (owner):** see [phase 1 by-hand steps](#phase-1-what-only-the-owner-can-do)
  for the full list with times. In short: two channels, one Google Cloud
  project with one OAuth client (Personal), and one browser consent per
  channel. No review wait.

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
  - **Rate limits, per account.** Record writes cost points against "5,000
    points per hour and 35,000 points per day", with a CREATE at 3 points.
    `createSession` (login) is limited **per account** to "30 per 5 minutes"
    and "300 per day". All API requests are limited **per IP** to "3000 per 5
    minutes", so every account posting from the mini shares that one budget.
    Requests over a limit usually get HTTP 429. Source: the docs site's own
    Markdown on GitHub, [rate-limits.md](https://github.com/bluesky-social/bsky-docs/blob/main/docs/advanced-guides/rate-limits.md)
    (docs.bsky.app now redirects to bsky.network, which served empty pages to
    the fetcher on 2026-12-25). A post is one or two creates, so these limits
    are far above our volume.
  - **Not confirmed:** the maximum duration and whether video needs a verified
    email. The poster handles `VideoTooLong`, `UploadForbidden` and 429 with
    `Retry-After` generically ([startUpload](https://github.com/bluesky-social/bsky/blob/main/lexicons/app/bsky/video/startUpload.json),
    [XRPC spec](https://atproto.com/specs/xrpc)). Our clips are under 30 s, so
    duration is unlikely to bite.
- **Rules.**
  - "Automated bots that post to an account on an regular interval are
    welcome". Bots should not interact with users who haven't tagged them
    ([bot tutorial](https://atproto.com/guides/bot-tutorial)).
  - The community guidelines prohibit "undisclosed commercial content" and
    inflated engagement ([guidelines](https://bsky.social/about/support/community-guidelines)).
    So the profile and posts must say plainly that these are our own games.
  - The developer guidelines define spam to include "Generating automated or
    bulk interactions, including any that would cause a notification to a
    user like a message, follow, like or reply" ([developer-guidelines.md](https://github.com/bluesky-social/bsky-docs/blob/main/docs/support/developer-guidelines.md)).
    The poster creates posts and nothing else.
  - The bot self-label is for bot accounts. A studio account whose every post
    a person approved isn't one, so we don't set it.
- **Metrics.** `likeCount`, `repostCount`, `replyCount` and `quoteCount` are
  public. `viewCount` is returned only to the author "when eligible", and the
  eligibility rules aren't documented ([feed defs](https://github.com/bluesky-social/bsky/blob/main/lexicons/app/bsky/feed/defs.json)).
  Followers come from `getProfile` ([reading data](https://atproto.com/guides/reading-data)).
- **By hand:** an account and an app password per account, about 10 minutes
  each. See [phase 1 by-hand steps](#phase-1-what-only-the-owner-can-do).

### Instagram Reels and Threads (Meta): **phase 4, and no review needed**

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
  Advanced Access, so phase 4 starts with a live test.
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

  The recommendation is option 1. It is decided in phase 4, after a live
  test. (Cloudflare's presigned-URL support is not covered by this doc's
  research, so check it when building.)
- **By hand:**
  - Switch the Instagram account to professional.
  - Create a Meta developer account and app with the Instagram and Threads
    use cases.
  - Accept the Threads tester invite in Threads settings.
  - Generate the first tokens.
  - About an hour, with no review wait.

### TikTok (Content Posting API): **phase 5, not via the API, export by hand instead**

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

### X (API v2): **phase 6, if at all**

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

## Accounts: a studio brand and accounts per app

Decided 2026-12-25: support **both** a studio account (`stryin`) and an
account per app. Phase 1 sets up four: `stryin` and `Fathom` on YouTube, and
the same two on Bluesky.

### Account records

An account is a record in `publishing/accounts.json` (non-secret; secrets live
in the credential file it points to):

```jsonc
"yt-fathom": {
  "platform": "youtube",
  "handle": "@fathom-example",            // example; the real handle is the owner's choice
  "owner": "fathom",                      // "studio" or a project slug
  "credentials": "~/.silkworm-publish/yt-fathom.json",
  "platform_account_id": "UC…",           // filled by `connect`, checked before every upload
  "enabled": false, "dry_run": true,
  "slots": ["17:00"], "daily_cap": 1, "min_gap_h": 4,
  "token_expires_at": null, "last_refresh_ok": null
}
```

- **Owner.** `studio` or an app's project slug. An app maps to **zero or more**
  accounts: those whose owner is its slug, plus studio accounts, which every
  app may target. An app with no accounts of its own posts only to studio
  accounts, or nowhere.
- **Ids** are `<platform-prefix>-<name>` (`yt-stryin`, `yt-fathom`,
  `bsky-stryin`, `bsky-fathom`). The id, not the handle, is what posts and
  approvals reference, so a renamed handle doesn't break history.
- **Who edits accounts.** `silkworm social account add|edit|disable` from the
  owner's own terminal. The file is on the operator's protected list, and no
  turn can change `enabled`, `dry_run` or the caps (as before).

### Targets and caption overrides

A recipe names its default targets per platform, by role rather than by id, so
the same recipe works when an app gains or loses an account:

```toml
[recipes.rules.targets]
youtube = ["own", "studio"]      # Fathom channel, cross-posted to stryin
bluesky = ["own", "studio:quote"] # Fathom account posts; stryin quote-posts it
```

- When a piece is captioned, Silkworm creates **one post per target account**,
  each `pending`. On the card the owner can untick a target (the post becomes
  `rejected`) or add another enabled account.
- The caption call writes **one base caption per platform**. Each post has an
  optional `caption_override` (and `title_override` on YouTube). The text that
  is approved and published is the override if set, else the base. Editing
  the base clears approval only on posts without an override; editing an
  override clears only that post.
- **Cross-post modes.** `studio` means a separate upload with its own caption.
  `studio:quote` (Bluesky) means the studio account quote-posts the app
  account's post after it is live, so the video is uploaded once. A quote post
  is a post whose embed is a record ([embed/record.json](https://github.com/bluesky-social/bsky/blob/main/lexicons/app/bsky/embed/record.json)).
  It waits in `scheduled` until the post it quotes is `posted`, and fails with
  that reason if the quoted post fails.

### Approval is per post, per account

Each target is its own post with its own approval hash, which already includes
the account id. So:

- The approve route takes **one post id** and refuses a list. There is no
  "approve all targets" button. Approving the Fathom post on YouTube leaves the
  stryin post on YouTube, and both Bluesky posts, `pending`.
- Rejecting or withdrawing one target touches only that post.
- A quote post's hash also covers the id of the post it quotes, so it can't be
  re-pointed after approval.

### Credentials

One file per account, outside every repo:

```
~/.silkworm-publish/                  mode 700
  google-oauth-client.json            the OAuth client (one per Cloud project, shared by YouTube accounts), mode 600
  yt-stryin.json                      {refresh_token, channel_id, obtained_at}, mode 600
  yt-fathom.json                      same
  bsky-stryin.json                    {handle, app_password, session: {refresh_jwt, saved_at}}, mode 600
  bsky-fathom.json                    same
```

- The OAuth client is not an account credential (it belongs to the Cloud
  project), so it is the one shared file.
- The same rules as before: rotating tokens are written atomically before use,
  nothing prints a secret, files arrive by AirDrop, scp or a terminal on the
  mini and never through chat or Slack. `connect` writes the YouTube token
  files itself; the owner places the Bluesky app passwords.
- `silkworm social status` lists each account as "set / expires in N days /
  last refresh ok / channel matches", per account.

### Rate limits per account

| Platform | Limit | Scope | What the poster does |
|---|---|---|---|
| YouTube | 100 uploads/day and 100/minute ([videos.insert](https://developers.google.com/youtube/v3/docs/videos/insert)); 10,000 other units/day ([quota costs](https://developers.google.com/youtube/v3/determine_quota_cost)) | **Per project**, shared by every channel | Counts uploads across all YouTube accounts against one project budget; our caps keep it under 10/day. |
| Bluesky | 5,000 write points/hour, 35,000/day; `createSession` 30 per 5 min, 300/day ([rate-limits.md](https://github.com/bluesky-social/bsky-docs/blob/main/docs/advanced-guides/rate-limits.md)) | **Per account** | Refreshes sessions instead of logging in, and stores the refreshed session per account. |
| Bluesky | 3,000 requests per 5 min (same page) | **Per IP**, shared by all accounts on the mini | Metrics reads for all accounts are spread out, not fired at once. |
| Bluesky | `remainingDailyVideos`, `remainingDailyBytes` ([getUploadLimits](https://github.com/bluesky-social/bsky/blob/main/lexicons/app/bsky/video/getUploadLimits.json)) | Per account | Checked before each upload. |

On top of the platform limits, Silkworm's own caps (`daily_cap`, `min_gap_h`)
are per account, so a studio cross-post never uses up an app account's slot.

### Posting the same video to several accounts on one platform

What each platform says, read 2026-12-25:

- **YouTube.** The spam policy applies to "coordinated networks of channels".
  It says "posting a few variations of a video is ok", but "we don't allow use
  of these tools to flood our platform with repetitive content", and bans
  "high volumes of similar content with minimal changes" and "Technical
  manipulation … designed to bypass abuse detection" ([spam policy](https://support.google.com/youtube/answer/2801973)).
  Nothing there addresses one owner putting the same video on two of their own
  channels. The developer policies allow "Promoting your own business or
  artistic enterprise by uploading original audiovisual content to YouTube or
  maintaining channel(s)" ([developer policies](https://developers.google.com/youtube/terms/developer-policies)).
- **Bluesky.** "Do not send spam or repeatedly post content in ways that
  disrupt normal conversations or service use" and "Do not artificially
  manipulate features or social signals to gain unearned reach". Alternative
  identities are allowed "without misleading other users", while "coordinated
  deception" is not ([community guidelines](https://bsky.social/about/support/community-guidelines)).
  Nothing addresses identical posts from two accounts one person runs.
- **Later platforms, for their phases.**
  - Meta (Instagram, Threads): spam includes posting "at very high
    frequencies", and lower-frequency accounts may be restricted "when other
    indicators of Spam (e.g., posting repetitive content)" are present
    ([spam](https://transparency.meta.com/policies/community-standards/spam/)).
    "Cross promotion that is not triggered by payment to a third party" is
    allowed (same page). Inauthentic behaviour covers networks of assets
    "controlled by the same individual" used to deceive ([inauthentic behavior](https://transparency.meta.com/policies/community-standards/inauthentic-behavior/)).
  - TikTok: "You can have multiple accounts … but not to deceive others", and
    "unoriginal or reused material without anything new" is ineligible for the
    For You feed ([integrity and authenticity](https://www.tiktok.com/community-guidelines/en/integrity-authenticity)).
    So a TikTok cross-post of the same clip would mostly go unseen.
  - X: the automation and platform-manipulation rules returned 403 to the
    fetcher ([automation](https://help.x.com/en/rules-and-policies/x-automation),
    [platform manipulation](https://help.x.com/en/rules-and-policies/platform-manipulation)).
    Read them by hand before phase 6.

None of the phase 1 platforms forbids a cross-post outright, and all of them
penalise repetition and anything that looks like a network inflating reach.
So the rules Silkworm enforces in code are:

1. **At most two accounts per piece per platform** (the app's own and one
   studio account). More is refused at draft time.
2. **Different text.** On one platform, the effective titles and captions of
   two posts of the same piece must differ (normalized: case, whitespace,
   hashtags and links stripped). Approve refuses otherwise, with the reason.
3. **Spaced out.** Uploads of the same piece to two accounts on one platform
   are at least 24 h apart. The scheduler puts the app account first and the
   studio copy in a later slot.
4. **Prefer sharing to re-uploading.** On Bluesky the studio default is
   `studio:quote`: one upload, then a quote post. YouTube has no repost, so a
   YouTube studio cross-post is a separate upload. The recipe may instead give
   the studio target a different variant (another level), which turns it into
   different content; this is the recommended setting once there are enough
   recipes.
5. **Disclosure everywhere.** Each account's profile says it is the studio's
   or the app's official account and links the other; the studio profile
   lists the apps it posts for. That is what keeps two accounts from being
   "misleading" or a hidden network.
6. **No engagement between our accounts by code.** The poster never likes,
   follows, replies or reposts. A quote post is the only cross-account action,
   it carries its own approved caption, and the owner approved it like any
   post.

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
| `publishing/store.py` | `Pieces` (rendered clips), `Posts` (one per target account) and `Accounts` over `jsonstore`, the state machine, approval hashing, and the cross-post rules (two accounts per platform, different text, 24 h apart). Pure, testable without a network. | no |
| `publishing/recipes.py` | Reads `.silkworm/clips.toml` from a project repo and validates it. | no |
| `publishing/render.py` | Runs a recipe: build, simulator takes, compose, verify, contact sheet. A subprocess job under the machine-wide simulator lock, like verify.py's suites. | no |
| `tools/clips/*.swift` | `record`, `compose`, `frames` and `check`, generalized from Fathom's `marketing/tools`. AVFoundation only (no ffmpeg on the mini), with Vision for OCR. | no |
| `publishing/captions.py` | One small-model call per piece: per-platform title and caption as JSON. Lengths and hashtags are checked in code. | **yes, the only place** |
| `publishing/adapters/{youtube,bluesky}.py` in phase 1; `{instagram,threads,manual,x}.py` later | `upload(post, media) -> (platform_id, url)`, `lookup(post)` for reconciling, `metrics(ids)`, `refresh_token()`. Every network call goes through an injected HTTP callable, like health.py's `gh`. | no |
| `publishing/poster.py` | The scheduler loop: due posts → adapter, with retry and backoff, the in-flight marker, and reconcile. Started with `daemons.start(_publish_scheduler, "publish", forever=PUBLISHING_ENABLED)`. | no |
| `publishing/metrics.py` | A daily pass before `DIGEST_AT`. Stores snapshots and hands `digest.py` a "Social" block. | no |
| health probe `publishing` | In health_probes.py: token time left, the last refresh result, and stuck or failed posts. | no |

### State files

These live under the bot's state directory beside `tasks.json`, all saved with
`jsonstore.save` (temp file, `os.replace`, `.prev` backup). The dashboard reads
them with `repair=False`. Each new path is added to `.gitignore`, and the
existing state-file ignore test is extended to cover it.

```
publishing/pieces.json      piece id -> {project, recipe, variant, captions: {platform: {title, text}},
                            media: {path, sha256, bytes,
                            duration, w, h}, contact_sheet, verify: {ok, checks[]}, rendered_at}
publishing/posts.json       post id -> {piece, platform, account, mode (upload|quote), quotes (post id),
                            state, caption_override, title_override, approval: {hash, by, via,
                            device, at}, slot_at, attempts, retry_at, inflight_at, platform_id,
                            url, error, events[]}
publishing/accounts.json    account id -> non-secret record (see Accounts above): platform, handle,
                            owner, credentials path, platform_account_id, enabled, dry_run,
                            slots, daily_cap, min_gap_h, token_expires_at, last_refresh_ok
publishing/metrics.json     post id -> [{at, views, likes, ...}] (YouTube rows trimmed at 30 days)
publishing/media/<piece>/   clip.mp4, contact.png, takes/ (raw takes deleted after compose)
```

Media retention follows artifacts.py: a posted piece's mp4 is pruned 30 days
after its last post, because the platforms hold the copy. Unposted pieces are
never pruned by age.

### Credentials

Per account, in `~/.silkworm-publish/`, as described under
[Accounts](#credentials). Two commands handle setup, both run only from the
owner's own terminal session on the mini (Screen Sharing), refused inside any
turn:

- `silkworm social connect youtube <account>` prints the consent URL, catches
  the loopback redirect, writes `<account>.json` (mode 600) and records the
  channel id it was granted. If that channel already belongs to another
  account record, it refuses.
- `silkworm social connect bluesky <account>` reads the app password file the
  owner placed, makes one session, stores it, and checks the handle matches.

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

- **Pending.** One post per target account (see [Targets](#targets-and-caption-overrides)).
  Captions and overrides are editable. Nothing here can move without you.
- **Approve** acts on one post. It stores `approval.hash = sha256(media sha256
  ‖ platform ‖ account id ‖ effective title ‖ effective caption ‖ visibility ‖
  mode ‖ quoted post id)` and who, through which verified channel, and when.
  Any edit to that post's text or to the file clears it; editing the base
  caption clears every post that uses it without an override. Approve also
  checks the cross-post rules (different text, at most two accounts per
  platform) and refuses with the reason.
- **Scheduled.** `slot_at` is that account's next free slot (for example
  Shorts at 17:00 local, at most one a day), at least 24 h after another
  account's upload of the same piece on the same platform. The owner can pin a
  time instead. A quote post's slot is "after the quoted post is posted".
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

- **Inbox (Needs you).** A new kind `post` in the `decide` section, **one card
  per piece**, with **one row per target account**:

  ```
  ┌ Fathom · rules · level 7 ─────────────────── [▶ clip] [contact sheet] verify ✓ ┐
  │ Base captions:  YouTube [title…] [description…]   Bluesky [text…]              │
  │ ▸ YouTube  @fathom   own     caption: base         pending   [Approve] [Reject]│
  │ ▸ YouTube  @stryin   studio  caption: override ✎   pending   [Approve] [Reject]│
  │   └ 24 h after @fathom · text differs ✓                                        │
  │ ▸ Bluesky  fathom.…  own     caption: base         approved ✓  out 17:00       │
  │ ▸ Bluesky  stryin.…  studio  quote of the row above pending   [Approve] [Reject]│
  │                                            [Edit base] [Later] [Reject piece]   │
  └─────────────────────────────────────────────────────────────────────────────────┘
  ```

  - Each row shows platform, handle, owner badge (`studio` or the app),
    whether its caption is the base or an override (tap to edit), its state,
    and its own **Approve** and **Reject**. There is no approve-all.
  - A row that breaks a cross-post rule shows why, and its Approve is
    disabled (the server refuses it anyway).
  - **Later** (snoozes.py) snoozes the whole card. **Reject piece** rejects
    every row still pending, which can't publish anything, so it may be bulk.
  - The card leaves Needs you when no row is `pending` or `failed`. The badge
    counts pieces with at least one such row, not posts.
  - A `failed` row turns the card into a `failed` card showing that row's
    platform error; the other rows keep their own state. Manual-target rows
    (TikTok, phase 5) make a `do` card with **Download**, **Copy caption** and
    **Paste URL**.
- **A "Posts" view** for the history, grouped by piece with a row per
  account, filterable by **app**, by **account** and to **studio** accounts
  only: scheduled (timeline by account), posted (URL, 24 h, 7 d and 30 d
  figures), rejected. It is read-only except **Withdraw** on a scheduled row,
  which withdraws that row only. It is added to `bin/dashshots` and checked at
  375 and 1280 widths like every dashboard view.
- **An "Accounts" panel** on the Posts view: each account's platform, handle,
  owner, enabled, dry run, next slot, token status and follower count. Read-only
  (accounts are edited from the terminal).
- **Slack board.** One line: "Posts: 3 waiting for review, next out 17:00
  (@fathom, Shorts)". There is no approve button in Slack. Approval needs the
  video in front of you, and see the gate below.
- **Digest.** A deterministic "Social" block, in roll-up order (below).

### How metrics roll up

The metrics pass stores snapshots **per post** (views, likes, reposts or
comments as each platform reports them) and **per account** (followers). The
three roll-ups are sums over those, defined so nothing is counted twice:

| Roll-up | Posts included | Followers |
|---|---|---|
| **Per account** | Posts made by that account | That account's follower count and its change |
| **Per app** | Posts of pieces whose `project` is the app, **on any account**, including studio cross-posts of its clips | The app's own accounts only (studio followers can't be split by app) |
| **Studio total** | Every post on every account | Sum over all accounts, studio and app |

- A view on the studio account's Fathom Short counts for Fathom and for the
  studio total, once each, and never twice within one roll-up.
- A Bluesky quote post's own likes and reposts count for the studio account;
  the quoted post's views stay with the app account.
- A metric a platform doesn't report (Bluesky views when not "eligible",
  YouTube figures older than 30 days, which are deleted by policy) shows as
  "not reported", never 0, and a sum over a mix says "at least N".
- YouTube roll-ups use windows of 30 days or less (24 h, 7 d, 30 d), because
  the raw figures are kept for 30 days only.
- The digest shows: the studio total line, then one line per app, then the
  per-account detail for accounts that posted yesterday, then failures and
  tokens within 14 days of expiry.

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
   - The route takes exactly one post id. A list, a piece id or a wildcard is
     refused, so one tap can approve only one account's post. A test drives
     the real route with two ids and checks both stay `pending`.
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
   approval mistake can't become a spam burst. The cross-post rules (two
   accounts per piece per platform, different text, 24 h apart) are checked
   again by the poster at publish time, not only at approval.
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
targets = { youtube = ["own", "studio"], bluesky = ["own", "studio:quote"] }  # later: instagram, threads, tiktok
captions = "fixed"   # phase 1: the hand-written defaults below; phase 2 switches to the model
default_captions = { youtube = { title = "…", text = "…" }, bluesky = { text = "…" } }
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
**untracked** in the fathom repo today. Phase 1 posts those three existing
clips (imported, not rendered), which proves the posting path without the
recipe machinery. Phase 2 commits the prototype to fathom and generalizes it
into Silkworm's `tools/clips/`, so apps supply only a TOML file.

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
| Approval | none | Your attention: one card per piece, one tap per target account (four in phase 1) |
| Posting, retries, reconcile, token refresh | none | YouTube, Bluesky, Instagram and Threads: $0. X if enabled: $0.015/post. Optional object storage for Meta: within any free tier at this volume. |
| Metrics, digest block | none | YouTube about 10 quota units a day. X Owned Reads about $0.001 each. |
| Building it | Silkworm tasks | The real token cost: 5 implementor tasks for phase 1, about 13 through phase 5, each reviewed (below) |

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
| Cross-posting reads as a spam network | Two accounts per piece per platform at most, different text required, 24 h apart, Bluesky studio copies are quote posts of one upload, each profile discloses the other, and no automated engagement between our accounts ([rules above](#posting-the-same-video-to-several-accounts-on-one-platform)). |
| Approving one target publishes another | Approval is per post: the route takes one post id, the hash includes the account id, and a test drives the route with two ids. |
| A token uploads to the wrong channel | `connect` records each token's channel id; the poster calls `channels.list mine=true` before the first upload per run and refuses on mismatch. |
| Personal OAuth refuses Brand Account channels | Tested first (P1.1), before any other YouTube work. Fallback: an unverified External app in Production, one project only. |
| Brand risk from a bad caption | Captions are editable on the card, and an edit clears the approval. Model output is validated and has a human-written fallback. |

## Decided 2026-12-25

These replace the two open questions the first version of this doc asked.

### 1. Accounts: a studio brand **and** accounts per app

The owner chose both. The first version recommended a studio account only;
that recommendation is withdrawn. What it means for the design:

- Accounts are records (platform, handle, owner = `studio` or an app slug,
  credential file path outside any repo), and each app maps to zero or more
  of them. See [Accounts](#accounts-a-studio-brand-and-accounts-per-app).
- A draft targets one or more accounts, with per-account caption overrides,
  and approval is **per post per account**. Approving one target never
  publishes another.
- Credentials are one file per account in `~/.silkworm-publish/`, never in a
  repo or in chat.
- Cross-posting the same clip to two accounts on one platform is allowed but
  limited by code: two accounts at most, different text, 24 h apart, and on
  Bluesky a quote post instead of a second upload.
- Metrics roll up per account, per app (including studio cross-posts of that
  app's clips) and as a studio total, with no double counting.
- The cost the first version warned about is real but bounded: phase 1 has
  four accounts (two platforms × studio and Fathom), and each further app adds
  at most one account per platform. The one technical risk is YouTube Personal
  mode and Brand Account channels, which P1.1 tests first.

### 2. Platforms: YouTube Shorts and Bluesky first

| Phase | Platforms |
|---|---|
| 1 | YouTube Shorts and Bluesky, studio and Fathom accounts, posting existing Fathom clips |
| 4 | Instagram Reels and Threads |
| 5 | TikTok, as a manual-export card |
| 6 | X, only after its automation rules are read by hand |

Phases 2 and 3 (recipe rendering, metrics) are platform-independent and come
between, so the later platforms start with clips and numbers already flowing.

## Build plan

Each numbered item below is one task, fileable with its text as the goal. They
are ordered: each lands, is deployed and works before the next is filed (no
stacking; a task that needs the previous one's code is filed with `silkworm
task --after <id>`). Tasks are implementor tasks on the **silkworm** project
unless they say **fathom**. Both projects had `test_cmd` set and `auto_merge`
on as of 2026-12-25, so they run unattended. "Owner" items are not tasks.

### Phase 1: what only the owner can do

Times are estimates; none involves a review wait. Steps 1–3 are needed before
P1.1 can finish, step 4 before P1.4, steps 5–6 at the end of P1.4 and P1.5.

| # | Step | Rough time |
|---|---|---|
| 1 | **Pick handles** for the studio (`stryin`) and Fathom on YouTube and Bluesky, and write the one-line profile text that says these are the studio's and Fathom's official accounts, each linking the other and the App Store page. | 10 min |
| 2 | **Create the YouTube channels** under your Google account: the `stryin` channel and a Fathom channel, as **Brand Account** channels ("Create channel … creates a new Brand Account", [create a channel](https://support.google.com/youtube/answer/1646861)). Set name, handle, profile text and the App Store link. If you already use your personal channel for something else, leave it alone. | 20–30 min for both |
| 3 | **Google Cloud project and OAuth client.** Create one project; enable **YouTube Data API v3**; set the OAuth audience user type to **Personal** *before* creating any client (one-way, [15549945](https://support.google.com/cloud/answer/15549945)); create an OAuth client of type **Desktop app** (the loopback redirect is still supported for Desktop app clients, [loopback migration](https://developers.google.com/identity/protocols/oauth2/resources/loopback-migration), [desktop apps](https://developers.google.com/youtube/data/guides/auth/installed-apps)); download its JSON and put it on the mini as `~/.silkworm-publish/google-oauth-client.json` with mode 600 (AirDrop or scp, never chat). If P1.1 finds Personal refuses Brand Accounts, you redo this step as External → Production and delete this project (another ~20 min). | 30 min |
| 4 | **Bluesky.** Create two accounts (studio and Fathom), verify their emails, set the profile text from step 1. In each account's settings create an **app password** ([auth](https://atproto.com/guides/auth)) and save it on the mini as `~/.silkworm-publish/bsky-stryin.json` and `bsky-fathom.json` (`{"handle": "…", "app_password": "…"}`, mode 600). Custom-domain handles (e.g. on stryin.com) are optional and can come later. | 30 min for both |
| 5 | **Consent, once per YouTube channel.** On the mini (Screen Sharing), run `silkworm social connect youtube yt-stryin`, then `yt-fathom`, choosing the matching channel in Google's picker; then `silkworm social connect bluesky bsky-stryin` and `bsky-fathom`. Report what `silkworm social status` shows. | 15 min |
| 6 | **Switch on.** Add `PUBLISHING_ENABLED=1` to Silkworm's `.env`, enable the four accounts with `silkworm social account edit … --enable`, look at each account's dry-run results on the Posts view, then turn `dry_run` off one account at a time. | 15 min, spread over P1.4–P1.5 |
| 7 | **Privacy page.** Add a line to stryin.com's privacy page that the studio posts its own clips through the YouTube API ([developer policies](https://developers.google.com/youtube/terms/developer-policies) require a policy). | 10 min |

About 2–2.5 hours in all, spread over the phase.

### Phase 1: post to YouTube Shorts and Bluesky, studio and Fathom

Done when the three existing Fathom prototype clips (`marketing/fathom-clip-a/b/c.mp4`)
have each been posted, after per-account approval on the dashboard, to the
Fathom account on both platforms, and at least one has been cross-posted to
the studio account on each (a separate upload on YouTube, a quote post on
Bluesky), with no post going out that wasn't approved for its own account.

**P1.1 YouTube connect and the Brand Account check.** Add
`publishing/accounts.py` (the account registry on jsonstore, `accounts.json`
git-ignored), `silkworm social account add|edit|disable|list`, `silkworm
social connect youtube <account>` (installed-app loopback flow using
`~/.silkworm-publish/google-oauth-client.json`, refresh token written
atomically mode 600, `channels.list mine=true` to record the channel id,
refusing a channel already recorded for another account, refusing inside any
turn) and `silkworm social status` (per account: set, channel id matches,
last refresh; never a secret). No uploading.
*Done when:* tests with a fake Google server cover the token write, the
duplicate-channel refusal, the in-turn refusal and that no output contains a
token; and the owner has run `connect` for `yt-stryin` and `yt-fathom`. The
result is recorded in this doc's YouTube section: either two different
channel ids under Personal mode, or the exact error and the fallback (External
→ Production) as a needs_user step. The task ends needs_input until the owner
has run it.
*Status 2026-12-26:* built (`publishing/accounts.py`, `silkworm social
account|connect|status`, tests/test_publishing_accounts.py). Consent asks
once for `youtube.upload`, `youtube.force-ssl` (pubinbound's comments) and
`yt-analytics.readonly`. `status --live` refreshes each token and re-asks
`channels.list`. The owner's connect run (steps 1–3, 5) is pending; its
result goes here.

**P1.2 Store, targets and cross-post rules, plus clip import.** Add
`publishing/store.py`: pieces, posts and accounts on jsonstore (new paths
git-ignored and added to the state-file ignore test); the post state machine;
per-post approval hashing over media sha256, platform, account id, effective
title and caption, visibility, mode and quoted post id; base captions with
per-post overrides; targets resolved from roles (`own`, `studio`,
`studio:quote`) against account owners; the cross-post rules (at most two
accounts per piece per platform, normalized text must differ, 24 h spacing,
quote waits for its quoted post); per-account caps and min gap; 14-day
staleness. Add `silkworm social import <project> <mp4> --captions <toml>`,
which checks the container (1080×1920, H.264, AAC present, 8–60 s, moov at
front) and creates a piece plus one pending post per target.
*Done when:* tests cover every transition and refusal: editing an override
clears only that post; editing the base clears posts without overrides; a
hash mismatch refuses; approving one post leaves its siblings pending; a third
account on one platform, identical normalized text, and a studio upload under
24 h after the app's are each refused; caps and the 4 h gap hold; a stale
approval returns to pending; a restart while `publishing` gives `unknown`. An
AST test shows `store.approve` has one caller. Importing the three Fathom
clips creates pieces with four pending posts each.

**P1.3 Dashboard: post card, Posts view, Accounts panel, approval gate.** Add
the inbox kind `post` (one card per piece, one row per target account with its
own Approve and Reject, rule violations shown, Reject piece, Later), `POST
/publishing/approve|reject|edit|withdraw` behind `dashowner.verify` and the
cross-site checks, taking exactly one post id, and the Posts view (grouped by
piece; filters by app, account and studio) with the read-only Accounts panel.
*Done when:* approving one row as the owner records `approval` with the device
and leaves every other row pending; a request with two ids, a piece id, from
loopback, from an agent-shaped connection or with `SILKWORM_TASK_ID` set is
refused (tests drive the real route); `bin/dashshots` shots of the card and
Posts view at 375 and 1280 are viewed.

**P1.4 Poster and Bluesky.** Add `adapters/bluesky.py` (per-account session
refresh stored back to its own file, `getUploadLimits`, video upload, post
with embed, quote post with record embed, `lookup` by pre-chosen rkey),
`silkworm social connect bluesky <account>`, `poster.py` with
`_publish_scheduler` (per-account slots, caps and the publish-time recheck of
cross-post rules), the startup reconcile sweep, the `drain.busy` hook,
`PUBLISHING_ENABLED`, and the `publishing` health probe (one row per account).
*Done when:* dry runs for `bsky-fathom` and `bsky-stryin` reach `posted (dry
run)`; after the owner approves and flips `dry_run`, one Fathom clip posts on
`bsky-fathom` and its approved quote post follows on `bsky-stryin`, both URLs
stored; approving only the Fathom row posts only that row; a simulated
timeout ends in `unknown` and reconciles to `posted` without a second post;
a refresh failure on one account pauses only that account.

**P1.5 YouTube Shorts.** Add `adapters/youtube.py` (resumable `videos.insert`
with explicit `privacyStatus`, a marker in the description for `lookup`, the
per-project upload budget counted across all YouTube accounts, and a
`channels.list mine=true` check before each run's first upload that refuses on
a channel mismatch).
*Done when:* after per-account approval a Fathom clip posts publicly as a
Short on `yt-fathom`, and its studio copy with a different title posts on
`yt-stryin` at least 24 h later; a token whose channel differs from its
account record is refused; a revoked token gives `failed` with Google's error
and pauses only that account's posts; the health probe shows four accounts ok.

### Phase 2: clips from recipes

**P2.1 (fathom) Commit the clip prototype.** Commit `marketing/tools/`
(scripts and specs, not raw takes) and add `-eventlog` events for level start
and win.
*Done when:* tools and specs are on main, `.gitignore` covers `marketing/raw/`
and the mp4s, and a debug run with `-eventlog -autoplay` writes `level_start`
and `win_card` lines with timestamps.

**P2.2 Clip toolchain and render.** Add `tools/clips/` (record, compose with
event cuts and audio mux, frames), `publishing/recipes.py` and `render.py`
with the `clips.toml` schema including `targets`, Silkworm's own simulator by
UDID under the machine-wide simulator lock, and Fathom's `.silkworm/clips.toml`
with recipes `rules`, `deep_solve` and `looks`.
*Done when:* `silkworm social render fathom rules` produces a 1080×1920 mp4
with an AAC track and a contact sheet that is visually checked, and the piece
lands with one pending post per target; tests cover schema errors, unknown
target roles and the simulator lock.

**P2.3 Render verifier.** Add `tools/clips/check.swift` (container, variance,
frozen-frame and OCR deny-list checks) and reference-layout comparison.
*Done when:* the four planted bad clips (black, frozen, debug overlay,
test-ad banner) each fail their own check, the three real Fathom renders
pass, and removing each check makes its planted clip pass.

**P2.4 Captions.** Add `publishing/captions.py`: one structured call per piece
writing base captions per platform, model id pinned, code-checked lengths,
fallback to the recipe's defaults; overrides are untouched.
*Done when:* a Fathom piece gets valid base captions; a forced failure and a
too-long output both give the fallback with no retry loop; tokens per call
are logged.

**P2.5 Weekly renders.** Add `_clip_scheduler` (weekly per recipe, one push per
batch, `seen` variants).
*Done when:* a Sunday render produces pending pieces and exactly one
notification, and a variant is not reused.

### Phase 3: metrics and roll-ups

**P3.1 Metrics and digest.** Add `publishing/metrics.py` (daily pass before
`DIGEST_AT`, per-post and per-account snapshots, YouTube trimmed at 30 days,
Bluesky reads spread under the per-IP limit), the roll-ups (per account, per
app across accounts, studio total), the digest "Social" block, and numbers on
the Accounts panel.
*Done when:* from a fixture store with a studio cross-post, a Fathom view
counts once for Fathom and once in the studio total and never twice in either;
a missing metric shows "not reported" and sums say "at least"; the digest
shows totals, per-app lines and per-account detail.

### Phase 4: Instagram Reels and Threads

**P4.1** Settle hosting with a live test (presigned object store vs Facebook
Login for Business), add account records for the studio and Fathom on both,
`adapters/instagram.py` and `threads.py`, and a weekly token refresher with
atomic rotation, applying the same cross-post rules (Meta's spam policy names
"repetitive content", above).
*Done when:* one Reel and one Threads video post to the Fathom accounts after
per-account approval; the hosted object is gone afterwards; a refresh rewrites
each account's token file and the probe shows the new expiry; a token under
24 h old is not refreshed.

### Phase 5: TikTok by hand

**P5.1** Add the `manual` adapter (a `do` card with Download, Copy caption and
Paste URL) for TikTok accounts, studio and per app.
*Done when:* an approved TikTok row becomes a `do` card and closes on a pasted
URL, and the cross-post rules apply (TikTok excludes "reused material" from
the For You feed, so the studio default is a different variant).

### Phase 6: X

**P6.1** Only after the owner has read X's automation and platform-manipulation
rules by hand (both returned 403 to the fetcher): an X adapter with OAuth 2.0
PKCE, chunked upload and a per-post cost line.
*Done when:* one approved post goes out on one X account and its $ cost is
recorded.

### Later: more apps

Adding an app is configuration, not a task per platform: account records for
the app (if it gets its own accounts) and a `clips.toml`. File one task per app
when it is ready, done when its first piece reaches a pending card with the
right targets.

### Ready to file now

Only **P1.1**, with its paragraph above as the goal. P1.2–P1.5 follow one at a
time, each after the previous lands and is deployed. The owner's steps 1–3 can
start today.
