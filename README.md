# PriceLens

[![tests](https://github.com/AshleyKimm/pricelens/actions/workflows/tests.yml/badge.svg)](https://github.com/AshleyKimm/pricelens/actions/workflows/tests.yml)

Photograph a store receipt, use a vision AI model to extract the store, date, and line items, and
**verify the result with code** before it enters a price history database. Then search a product
and compare its price across stores and over time, split bills with friends, and share what you cook.

> Status: **Layers 1-7 built** (extraction + verification, categorization, web interface, reliability, expense
> splitter, accounts and profiles, food posts and recipes). All evals are complete.
> See [PLAN.md](PLAN.md) for the full plan and the reasoning behind each decision.

## What it does

- `pricelens add receipt.jpg`: redacts the image locally, extracts structured JSON with a vision model,
  verifies it with code, and stores it in SQLite with the raw printed line text.
- `pricelens review ...`: lists flagged receipts and lets you approve or reject them, or export the JSON, fix it, and
  import it, which re-runs verification.
- `pricelens prices <item>`: price history and increases/decreases, from **verified receipts only**.
- `pricelens categorize`: assigns each item a category from a **fixed list of 17** (or `uncertain`), a
  base product name for cross-store comparison ("BNNA ORG" -> `bananas`), and a variety (`organic`).
  Results are cached per store and printed name, so the same text is never sent twice.
- **Unit prices:** the AI reads pack sizes from printed names ("LG EGGS 24CT" -> 24, "EVOO 16.9OZ" -> 16.9 fl oz),
  and code checks that the number is actually printed before using it. Products are compared per egg / per lb /
  per gal (imperial, default) or per 100 g / 100 ml (metric), so a 30-pack and a 6-pack compare fairly, and switching
  pack size never counts as a price change. In the live run the check rejected 7 made-up sizes (scale weights).
- `pricelens label list|fix`: review flagged labels and correct them. Human corrections are never overwritten
  by the AI and are saved as regression test cases.
- Handles item discounts, coupons, refunds, multi-buys ("2 @ 1.50", "3 for $5"), weighed items,
  missing subtotals, multiple tax lines, many date formats, and currencies with no minor unit (IDR).

## Web interface

```bash
.venv\Scripts\python -m pricelens demo build              # rebuild data/demo.db from committed files (0 API calls)
.venv\Scripts\python -m pricelens serve --mode demo       # http://127.0.0.1:8000, fake data, read-only
.venv\Scripts\python -m pricelens serve                   # local mode: your database; log in (first visit: sign up)
.venv\Scripts\python -m pricelens serve --lan             # same, also reachable from your home network
```

- **Feed:** food posts from people you follow (or everyone), with reactions, comments and optional linked groceries.
- **Prices:** search, plus the lowest current price and how many stores sell it.
- **Product page:** latest price per store (with variety), the price-over-time chart, price changes, and every purchase.
- **Receipts:** the redacted image next to the extracted lines and the result of each check.
- **Labels:** AI labels with review flags. In local mode each row has a correction form, and corrections become regression cases.
- **Split bills:** groups, a per-line split page and a settle-up summary (see below). The demo has one read-only example group.
- **Type in a receipt** (local mode): a form for receipts without a photo, checked by the same rules as AI output.
- **Recipes:** ingredients with the cheapest current price and store for each, and when you last bought it.
- **People and profiles:** picture, bio, followers and following, posts and recipes, and an e-Transfer Copy button.

The header has two switches: imperial/metric units, and the theme (auto follows the OS, or pick light or dark). Both are
cookies set by a plain link. The only JavaScript is a 60-line, same-origin script for the Copy buttons.

All screenshots use the synthetic demo data (fake stores, prices and names), in light mode.

| Compare prices | Price history |
|---|---|
| ![Product search with the best latest price per product](docs/screenshots/products.png) | ![Milk: latest price per store and a price-over-time chart](docs/screenshots/product.png) |

![A receipt: the redacted image next to the extracted lines and the result of each check](docs/screenshots/receipt.png)

### Public demo (GitHub Pages, auto-updating)

**Live demo: https://ashleykimm.github.io/pricelens/** (fake data, read-only).

The demo is read-only with fixed fake data, so every page can be rendered ahead of time: `python -m pricelens demo
static` visits the demo app in-process, follows every internal link from `/`, and writes one HTML file per page
(156 pages, including the fake users' profiles, posts and recipes: the whole site in imperial, and again under
`metric/`). The workflow `.github/workflows/pages.yml` runs on
**every merge to `main`**: tests, then `demo build` + `demo static`, then publish to GitHub Pages. So the demo always
runs the current code, with nothing to update by hand, no server and no API key.

- **A broken link fails the export.** Every link the crawler follows must return 200, and a test checks that every
  link in the output points to a file.
- **Relative links only**, so the folder works at any address: `/pricelens/`, a sub-folder of another site, or from disk.
- **Left out, because they need a live server:** the search box (the home page already lists every product) and the
  theme switch (pages follow the visitor's light/dark setting). The units switch still works: it links between the
  imperial and metric copies of the same page.
- **Security without a server:** GitHub Pages can't send headers, so each page carries its CSP in a `<meta>` tag.

One-time setup: repo **Settings → Pages → Source: GitHub Actions**. To embed it in another page:

```html
<iframe src="https://ashleykimm.github.io/pricelens/" title="PriceLens demo" loading="lazy"
        style="width:100%;height:820px;border:0;border-radius:16px"></iframe>
```

To run the live (server) demo somewhere instead, `serve --mode demo` works behind any host, and
`PRICELENS_FRAME_ANCESTORS` lists the `https://` sites allowed to frame it (unset: none; local mode: never).

**Demo mode is read-only twice over:** the write routes aren't registered, *and* the SQLite connection is opened
`mode=ro`, so even a bug can't write. It needs no API key. It serves only images from `demo/images`, looked up by hash.
The chart is inline SVG drawn in Python (no JS, strict CSP: `default-src 'none'`).

## Quick start

```bash
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt   # pinned; the same file CI installs
copy .env.example .env          # then add GEMINI_API_KEY (from https://aistudio.google.com/apikey)
# Install Tesseract OCR (used for local redaction), e.g. on Windows:
winget install UB-Mannheim.TesseractOCR

.venv\Scripts\python -m pytest                       # unit tests, no API calls
.venv\Scripts\python -m pricelens add evals\synthetic\smoke_freshway.png
.venv\Scripts\python -m pricelens review list
.venv\Scripts\python -m pricelens prices yogurt
```

## How the AI output is verified

The model is never trusted to check itself. It **copies** the printed subtotal, tax and total and is told
never to calculate them. Code then checks the line items against those printed numbers:

| Rule | Check |
|---|---|
| V1 | line items (discounts negative) sum **exactly** to the printed subtotal |
| V2 | subtotal + tax + post-subtotal coupons/fees == printed total |
| V3 | no subtotal printed: items + tax == total (and a note that V1 couldn't run) |
| V4 | quantity × unit price == line total (rounding tolerance of at most qty × ½¢) |
| V5 | code re-parses the printed date and must agree with the model; no future or >5-year-old dates; ambiguous dates are noted |
| V6/V7 | required fields present; nothing unreadable; model didn't report poor legibility |
| V9 | currency is USD or CAD (anything else is flagged; USD and CAD are never compared) |
| V8 | every discount points at a real item line |
| S1 | no card- or loyalty-number-like text in the output (scrubbed before storage) |

Money is converted from the printed string to integer minor units in code, never stored as floats.
A receipt that fails any rule is **stored with `status = needs_review`** and kept out of all price
history until a human approves or corrects it.

**Example (live run, Gemini, fake receipt):** the printed subtotal was $16.95 but the items add to
$15.95. The model copied the printed value as instructed, and V1 flagged the $1.00 gap. If the model had
calculated the subtotal itself, this would have passed silently.

**What this cannot catch:** misreads that still add up, such as the wrong store name, the wrong date, or two prices swapped
between items. That is what the per-field eval is for.

### Verifying categorization (Layer 2)
- Categories are an `enum` in the output schema, so the model can't invent one.
- Code checks every batch: exactly the item ids sent come back, each once, or the whole batch is rejected.
  Names can't contain digits, sizes or prices. `uncertain` or below-high confidence goes to review.
- **Self-reported confidence turned out to be useless here:** the model said "high" for all 63 labels,
  including a wrong one ("CHEDDAR BLK", meaning block, became "black cheddar"). So accuracy is measured against labels,
  not trusted from confidence.
- **Preliminary live check** (18 synthetic receipts, `gemini-3.5-flash-lite`): categories 62/62; every
  product got one base name across all three stores (25/25). The first prompt version gave 39/62 exact names,
  mostly from inconsistent specificity ("whole milk" vs "milk"). Splitting **base name + variety** and sending
  the model the names already in use fixed that.

## Reliability (Layer 4)

```bash
.venv\Scripts\python -m pricelens batch evals\synthetic\receipts --workers 2 --rpm 10 --budget 15
.venv\Scripts\python -m pricelens retry-failed      # only the retryable failures, e.g. after a daily-quota stop
.venv\Scripts\python -m pricelens verify            # re-check everything stored; reports, fixes nothing
```
A run ends with a summary like `19 verified | 2 flagged | 1 failed | 0 already stored | 22 requests (0 retries)`.

### Design tradeoffs
- **Concurrency: threads, 2 workers, one writer.** The work is waiting on the network (and Tesseract runs as a
  subprocess), so threads are enough and simpler than processes. Workers redact, extract and verify; **only the main
  thread writes to SQLite**, because SQLite allows one writer and this rules out "database is locked" races. Each receipt
  is still its own transaction. The default is 2 workers at 10 requests/min, because on the free tier the
  bottleneck is the **daily** quota (20/day), not speed. A test runs 8 workers on 40 receipts and checks every write
  came from one thread.
- **Retry policy: retry only what can succeed.** Timeouts, connection errors, 5xx and per-minute 429s are retried with
  exponential backoff and full jitter (max 4 attempts, honoring the server's wait hint). Auth errors, 400s, refusals,
  unreadable images and malformed output fail immediately: retrying the same input gives the same answer.
  A **daily-quota** 429 stops the run (retrying for 15 hours is pointless), and `retry-failed` resumes later.
- **Circuit breaker, from a real incident.** During a 45-minute Gemini outage, my first retry loop sent 24 requests
  into it. Now 3 consecutive failures pause the run, one probe is sent, and if that fails the run stops with a clear message.
  A test replays the incident: 4 requests instead of 24.
- **Budget:** `--budget` caps requests per run, retries included, because failed attempts may count against quota.
- **Storage:** SQLite with plain SQL and numbered migrations: zero setup, one file, and the schema history is
  readable. The trade-off is a single writer, which the one-writer design above works around. A multi-user
  deployment would move to Postgres.
- **Idempotency:** the image hash is `UNIQUE`, so re-running a batch inserts nothing twice and makes no API calls for
  stored images. Two *different* photos of the same receipt (same store, date and total) are flagged `D1`, never
  silently merged.

## Splitting bills (Layer 5)

Make a group, add people, add receipts and say who paid each one, then tick who shares each line. The group page
shows each person's balance and the payments that settle it, e.g. "Jordan pays Sam $22.24".

![A group: settle-up payments, balances, receipts and people](docs/screenshots/group.png)

**Two ways to add a bill to a group** (local mode), both on the group page:

- **Choose a saved receipt.** Every saved receipt is listed with its own "Paid by" choice and an Add button. One that
  can't be added still shows, with the reason ("needs review first", "in CAD, this group is USD", "already in this
  group"), so a receipt is never silently missing from the list.
- **Type in a bill.** Store, date, who paid, the lines as printed, tax and total. It's checked by the same `verify()`
  as AI output, saved only if it passes, and added to the group in one step. If a check fails nothing is saved, the
  form keeps what you typed, and it says which check failed:

![Typing in a bill: the items add up to $18.50 but the subtotal says $18.05, so check V1 stops it](docs/screenshots/bill-check.png)

Then tick who shares each line. Each person is a toggle; "Custom split" takes shares, percents or exact amounts:

![Splitting a receipt line by line](docs/screenshots/split.png)

- **Only verified receipts can be split.** A receipt that fails a check can't be added, and one that stops being
  verified later (corrected or re-checked) is left out of the totals until it passes again.
- **Typed-in receipts go through the same checks.** The form builds the same `ExtractedReceipt` the AI fills in and runs
  the same `verify()`, so a typo is caught by V1/V2 exactly like an AI misread. Nothing typed in is sent to a model.
- **Split a line** evenly (tick boxes), by shares (2:1), by percent, or by exact amounts (which must add up to the
  line). A discount stays with its item. Tax, fees and receipt-level coupons are shared in proportion to each
  person's lines.
- **Rounding never loses a cent.** Shares use the largest-remainder method (floor everything, give the leftover
  cents to the largest fractions, ties by person id), and code asserts that each receipt's shares add up exactly to the
  printed total. A test checks this, plus "balances sum to zero" and "everyone ends at zero", on 2,000 random receipts.
- **Settling up takes at most n − 1 payments** for n people with a balance: the person who owes most pays the person
  owed most, which clears at least one person per payment. This isn't always the fewest possible payments (finding
  that is NP-hard in general), so the app doesn't claim it is.
- **Privacy:** people's names stay in the local database and never go to any model. The demo uses fake names.
- **Not built (yet):** a browser photo-upload page. Real photos may only go to a no-training provider, and a browser
  upload needs a new dependency (`python-multipart`), so photos go through `pricelens add photo.jpg` for now.

## Accounts, profiles and e-Transfer (Layer 6)

Local mode needs a login. The first account created takes over the receipts and groups that existed before, so
upgrading loses nothing. `serve --lan` makes the app reachable from phones and laptops on your home network (plain
HTTP, so it warns that passwords cross your Wi-Fi unencrypted; use it only on a network you trust).

- **Invite-only sign-up:** after the first account, signing up needs an invite link, made in **Settings → Invite a
  friend** (or `python -m pricelens user invite [username]` on the computer that runs the app). A link works once
  and expires after 7 days; like session tokens, only its SHA-256 is stored, and it's shown once, on the page, never
  in a redirect URL. Claiming the invite and creating the account happen in one transaction, so one link makes
  exactly one account. The new account and the inviter follow each other, because both chose to connect. Before
  this, a guest on your Wi-Fi could make an account.

| Profile | People |
|---|---|
| ![A profile with picture, bio, follower counts and an e-Transfer Copy button](docs/screenshots/profile.png) | ![The People page: everyone on this app, with follower counts](docs/screenshots/people.png) |

- **Passwords:** scrypt from the standard library (salted, 16 MB of memory per guess), compared in constant time.
  Logging in as a non-existent user costs the same as a wrong password, so timing doesn't reveal usernames. After 5
  wrong passwords for a username, each try waits 2 s, 4 s, 8 s... (capped at 15 minutes). The counter uses the same
  spelling rules as the login, so `@alex` and ` ALEX ` count against `alex` too, and it remembers at most 10,000
  names, dropping ones that aren't being slowed down first, so a flood of fake names can't fill memory or reset it.
- **Sessions:** a random token in an `HttpOnly; SameSite=Lax` cookie (`Secure` over HTTPS). The database stores only
  the token's SHA-256, so a copied database can't log anyone in. 30-day expiry; changing your password logs out every
  other device. Every POST also passes the same-origin check (the `Origin` header, and `Sec-Fetch-Site`, which
  also refuses other ports on localhost).
- **Who sees what:** your receipts are yours, plus members of a group a receipt is in. Product prices are pooled
  (store, date, price, never who bought it), because pooled prices are the point of the app. Groups are visible
  to their members only; a group you can't see is a 404, not a 403, so it doesn't reveal that it exists.
- **Profile pictures:** uploaded with `python-multipart` (the one new dependency), opened with Pillow, which refuses
  anything that isn't a real image or that decodes to more than 40 million pixels, centre-cropped to 256x256 and
  re-saved as JPEG. Re-saving drops all metadata, including a phone photo's GPS location. Stored and served by hash.
- **Split bills with accounts:** add a **friend** (you follow each other) in one click, or type a name for someone
  without an account and **link** them later. Their lines and the receipts they paid move to the account in one
  transaction. Friends only, because a group shows its members' e-Transfer details: a one-way follow would let a
  stranger add you to a group and read yours. Typed names can't start with `@`, the key that account people use.
- **e-Transfer:** save an Interac e-Transfer email or phone (validated, phone normalized to `416-555-0199`). Settle up
  shows it next to each payment, with **Copy email** and **Copy amount** buttons; profiles show it only to the person
  and to people who share a group with them.
- **The Copy button** is `static/copy.js`: the CSP allows scripts from this site only (`script-src 'self'`, no inline
  code). Buttons start `hidden`, so without JavaScript there's no dead button. `navigator.clipboard` needs HTTPS or
  localhost, so on plain HTTP over Wi-Fi it falls back to the older `execCommand("copy")`.

## Food posts and recipes (Layer 7)

| Feed | Recipe: where to buy each ingredient |
|---|---|
| ![The feed: a food post with a photo, a recipe link, linked groceries and reactions](docs/screenshots/feed.png) | ![A recipe with the cheapest store for each ingredient](docs/screenshots/recipe.png) |

- **Posts:** a photo, a caption, or both, plus an optional recipe. Photos go through the same cleaning as profile
  pictures, with the long side capped at 1280 px.
- **Linking groceries is optional and per item.** The form lists lines from *your own verified* receipts; only the
  ticked ones are shown on the post (item, store, price, date), never the rest of the receipt. The server checks
  ownership again, so a crafted request can't link someone else's purchase.
- **Reactions:** ❤️ 😋 🔥 👏, one of each per person, click again to take it back. Comments up to 280 characters; you
  can delete your own, and any comment on your own post.
- **Feed:** *Following* (you + people you follow) or *Everyone*. Dates are absolute ("Nov 28, 2026"), so the static
  demo never goes stale.
- **Recipes:** title, servings, minutes, ingredients (amount + item), steps, optional photo, and the posts that say
  "I made this". Each ingredient is looked up in the verified price data: the **cheapest latest price** and store,
  how many stores sell it, a link to its price history, and **when you last bought it** (from your own receipts).
  If the full name isn't found, it tries shorter tails ("free-range eggs" -> "eggs").
- **"Nearby":** the app has no location data and doesn't collect it, so "where it's sold" means the stores in this
  app's verified prices. Adding location would be a privacy cost the project avoids everywhere else.
- **Demo:** four fake users with generated pictures, 5 posts with generated food pictures, 4 recipes, reactions and
  comments, all fake and read-only.

## Food type quiz

Like a personality quiz, but for food. Twelve either/or questions give one of **16 four-letter types**, one letter
per axis: **S**weet or sa**V**ory, **R**ich or **L**ight, **H**ot or **M**ild, **E**xplorer or **C**omfort. For example,
**VRHE · Street Food Hunter**. Taking it is optional. Your type shows as a **tag on your profile picture** (profile,
People page, post cards), and each type has a page listing who has it. Retake it or take it off in Settings.

| All 16 types | Tag on a profile |
|---|---|
| ![The 16 food types, each with an emoji, code, name and how many people have it](docs/screenshots/food-types.png) | ![A profile picture with a VRHE tag and a link to the Street Food Hunter type](docs/screenshots/profile.png) |

- **Scoring:** three questions per axis, so an axis can't tie: the letter picked two or three times wins. Questions
  alternate between axes. `foodtype.py` is plain data plus one pure function; a test checks all 16 types are reachable.
- **Stored** as one column on `users` (migration 009). It never goes to a model.
- **In the static demo** there's no server to post the answers to. A small script (`static/foodtype.js`, allowed by
  the same `script-src 'self'` CSP as the Copy button) scores them in the browser and opens the matching type page.
  Nothing is saved. In the app, the form posts to the server and works without JavaScript.

## Eval results

Full report, with 95% intervals and every failure listed: [evals/RESULTS.md](evals/RESULTS.md).
Run it with `python evals/run_eval.py synthetic|redaction|cord|report`.

**Synthetic receipts** (21 fake receipts with answer keys, read live by `gemini-3.6-flash`). These are clean,
generated images, so treat them as an upper bound, not as real-world accuracy:

| Field | Result |
|---|---|
| store, date, subtotal, tax, total | 21/21 each |
| line items found / price / kind (item, discount, coupon...) | 147/147 each |
| category (17 fixed categories) | 63/63 |
| same base name for a product at every store | 25/25 |
| egg pack sizes | 6/6 (95% CI 61–100%: too few to say much) |
| **misprinted receipts flagged by code** | **2/2, with 0 false alarms on 19 clean receipts** |

The model reported "high" confidence on 61 of 63 labels, so self-reported confidence carried almost no signal here.

**Redaction** (local OCR before and after, 0 API calls):
- **Sensitive values protected: 66/66.** 21 of 22 receipts had everything below TOTAL blacked out. The heavily
  blurred one was held back for review instead of being sent.
- **Item prices untouched by redaction: 117/117.**
- *How it got there:* the first version only boxed numbers OCR could read, which gave **59/66**. On the heavily blurred
  receipt it found none of the card, auth or member numbers and sent them visible, while the model read the rest of
  that receipt perfectly. The first gate then let a noisy receipt through because one line was boxed, while the card
  digits next to it weren't. Now only a located TOTAL counts as safe. Both cases are regression tests.

**CORD-v2** (real receipt photos from a public benchmark, Indonesian rupiah; [CORD](https://github.com/clovaai/cord)
by Clova AI, CC BY 4.0). 30 receipts, read live by `gemini-3.6-flash` over three days of free-tier quota.

| Field | Result (95% CI) |
|---|---|
| receipt extracted | 30/30 (89–100%) |
| item name | 78/79 (93–100%) |
| item count | 77/78 (93–100%) |
| item price | 76/78 (91–99%) |
| total | 28/30 (79–98%) |
| subtotal (when printed) | 17/18 (74–99%) |

Four receipts had a mistake. **Two were sent to review by code, and the other two changed no amount:**
- **A blank total** (test_065): the model returned *no* total rather than guessing one, as the prompt asks. Code
  flagged it (V6, "total missing").
- **An unreadable copy** (validation_073): the model copied `.20,000` with a stray leading dot. Code can't read that as
  money, so it flagged it (V6). The parser was deliberately *not* loosened to accept it, because `.50` means 50 cents in
  dollars, and tuning it to this one receipt would be fitting the eval.
- **A skipped 0-rupiah plastic bag line** (test_047): every sum still matches, so no arithmetic check can see it.
  This is a real limit of checking with arithmetic: a missing line with no price doesn't change any total.
- **A skipped subtotal** (validation_047): code fell back to items + tax = total (V3), which matched.

**False alarms:** the arithmetic checks flagged **0/30** correctly read receipts. Counting every check, there was
**1/30**: free add-ons printed with *no price* ("Free Mini Candle") came back as empty amounts, and code can't tell
"no price printed" from "price unreadable" (see Known limitations). Half the receipts (15/30) were also flagged for a
missing store name, because CORD photos often crop the header. Those flags are counted separately.

*Measurement lessons:* two of my first metrics were wrong, and the eval was fixed, not the numbers. "Blurry receipts
should be flagged" was a bad expectation (the model read the blurry one correctly). And comparing OCR text
before and after redaction blamed redaction for OCR noise. Overlapping redaction boxes against printed
prices measures it directly.

## Data sent to the model, and how it's protected

- **Only a redacted, re-encoded JPEG is sent**, plus a fixed prompt. No filename, user info, or metadata.
- **Local redaction first, in two layers** (Tesseract OCR on your machine):
  1. **Everything below the TOTAL line is blacked out.** Card, auth, change and loyalty lines are printed
     there, and nothing below TOTAL is needed for extraction. Finding the word "TOTAL" is much easier for OCR than
     reading a blurry card number. Noisy photos get a second, denoised OCR pass if the first misses it.
  2. **If TOTAL can't be found, the image is held back.** `batch` and `add --yes` refuse to send it (recorded for
     manual review). Interactive `add` shows the preview and requires typing `send`. An override exists only for
     the public/fake data folders.
  Masked card numbers, long digit runs and numbers on CARD/ACCT/MEMBER/AUTH lines anywhere else are also boxed.
  Re-encoding drops EXIF/GPS.
- **Backstop:** if card- or loyalty-like numbers still appear in the model output, the receipt is flagged
  and the text is replaced with `[REDACTED]` before storage.
- **Provider policy, enforced in code:** the default provider is the free Gemini API tier, where Google
  may use inputs to improve its products and human reviewers may read them. So the free tier **only accepts
  images from the public/fake data folders** (`evals/data/cord`, `evals/synthetic`, `demo/receipts`).
  Real receipts are refused before any processing. Requests also send `store: false`.
- **Keys:** API keys live in `.env` (gitignored) and are only read server-side.
- **Accounts and social data never go to a model:** names, passwords, e-Transfer details, profile pictures, posts,
  comments and recipes stay in the local database and `data/` folders. Only receipt images are ever sent, as above.

## Known limitations
- Redaction relies on OCR finding the TOTAL line. When it can't, the receipt is held back rather than guessed at,
  so very poor photos need a human decision. It also assumes payment details are printed below TOTAL. A receipt
  with a card number *above* TOTAL is only protected by the per-line rules.
- Free Gemini tier: **20 requests/day per model**. Categorization batches per store, so 18 receipts take 3 calls.
- Items from real (private) receipts are not categorized on the free tier, by design.
- Varieties aren't yet normalized across stores ("boneless" vs "boneless skinless", "80%" vs "80/20").
  Base names are, which is what comparison uses.
- Canadian receipts print "$" too. The model decides CAD vs USD from tax names (GST/HST/PST) and addresses, and
  can get it wrong. A wrong currency still passes the totals checks.
- A pack size is only used if its number is printed: "WHOLE MILK GAL" has no number, so milk falls back to
  per-package comparison.
- Product granularity is a judgment call. "cheese / cheddar block" and "cheddar cheese" are both defensible.
- Ambiguous numeric dates (03/04/26) are resolved by a configured locale (default US).
- A line printed with no price (a free add-on) can't be told apart from an unreadable price, so the receipt is
  flagged for review. Fixing this needs a way for the model to say "no price printed", which is a schema change.
- `serve --lan` is plain HTTP: fine on a home network you trust, not on public Wi-Fi. HTTPS would need a certificate.
- Local mode only answers to `localhost` and IP addresses (`http://192.168.1.20:8000` works with `--lan`). That
  blocks DNS rebinding, where a web page points its own domain at 127.0.0.1 to reach the app. To use a name like
  `mypc.local`, list it in `PRICELENS_ALLOWED_HOSTS` (space-separated).
- There's no password reset by email (no email server). On the computer that runs the app,
  `python -m pricelens user reset-password <username>` sets a new one and logs that account out everywhere.
- Product labels are shared by everyone (pooled prices group by them), so only the account that set up the app can
  correct them. Others see the Labels page read-only.
- Recipe ingredients are matched to products by name. "Large eggs" finds "eggs"; "scallions" won't find "green onions".
- Receipts added on the command line (`pricelens add`) belong to the first account.

## Design decisions
See [PLAN.md](PLAN.md). Each choice there has a one-line "Why".

## Project layout
```
pricelens/   cli, pipeline, extract (Claude/replay/fake), gemini, redact, verify, money, dates, prices, db, policy,
             categorize/labeling, units, reliability/batch/audit, split/groups/manual (Layer 5),
             accounts/avatars (Layer 6), social (Layer 7), foodtype (quiz), web/, demo, static_site (demo as static pages)
tests/       unit tests (no network, no API calls)
evals/       synthetic receipts; CORD download + eval runner
docs/        README screenshots (synthetic demo data)
```
