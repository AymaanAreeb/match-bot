# whmatch — Universal Want/Have Matching Bot

A category-agnostic Discord bot. People post what they **have** and what they
**want**; when two listings line up, both sides get introduced. Categories ship
as JSON configuration ("niche packs"), never as code — adding the tenth pack
costs no migration and no engine change.

---

## What this actually is

The matching engine is **not** a stable-matching (Gale–Shapley) system, and
calling it one would lead the design astray. Gale–Shapley needs two sides with
complete ordinal preference lists over each other. A want is not a ranking of
counterparties — it is a *predicate*: this item, up to this price, at least this
condition.

The right frame is **entity resolution / record linkage**, and the pipeline is
the standard one:

```
normalise  →  block (pg_trgm)  →  score (Fellegi–Sunter)  →  threshold  →  notify
```

Fellegi & Sunter (1969) is also where the three-way decision comes from. Their
model reserves a middle band between "match" and "non-match" rather than forcing
every pair to one side, which is why a borderline pair here gets a *"is this
it?"* prompt instead of being silently dropped or wrongly DMed.

The market-design side is Roth's: a marketplace works when it has **thickness**
(enough participants), avoids **congestion** (good matches are quick to find and
evaluate), and is **safe** to participate in honestly. Most of the non-matching
code in this repo — the seeding script, the confirm prompt, the reputation
counter, the report path — exists to serve one of those three.

---

## Quick start

> **Setting it up in a Discord server for the first time?**
> [docs/SETUP.md](docs/SETUP.md) walks through the Developer Portal, the invite
> URL, and the first `/have` — including which intents to leave *off* (all of
> them).

```bash
# 1. Postgres 16 with pg_trgm available
docker compose up -d db

# 2. Configure
cp .env.example .env         # then fill in DISCORD_TOKEN and DATABASE_URL

# 3. Install
python -m venv .venv && . .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

# 4. Migrate and seed the bundled packs
alembic upgrade head
python -m whmatch.seed --packs

# 5. Run
python -m whmatch
```

In a server, an admin runs `/config category` once to pick a pack, and people
can start posting.

### Docker

```bash
docker compose up --build
```

The image is a multi-stage build, runs as a non-root user, and reads all
configuration from the environment.

---

## Commands

| Command | Who | What |
| --- | --- | --- |
| `/have` | anyone | Offer something. Opens a short form for the category's attributes, or accepts them inline via `details:`. |
| `/want` | anyone | Ask for something. Same shape. |
| `/mylistings` | anyone | Your active (or all) listings here. |
| `/cancel` | anyone | Cancel one of your listings. |
| `/details-help` | anyone | The attribute vocabulary for a category. |
| `/confirm-trade` | anyone | Say whether a match turned into a trade. |
| `/reputation` | anyone | Someone's confirmed-trade count and account age. |
| `/report` | anyone | Report a scam or other abuse. |
| `/forget-me` | anyone | Hard-delete everything held about you. |
| `/my-data` | anyone | Download everything held about you here. |
| `/about` | anyone | What the bot does with your data, plus policy links. |
| `/config …` | Manage Server | Categories, thresholds, notification fallback, abuse limits. |
| `/report-activity …` | Manage Server | Activity, match rate, and threshold tuning. |
| `/moderate …` | Manage Messages | Open reports, remove listings, block users. |

Every response is ephemeral. The bot never posts a listing publicly.

---

## How matching works

### 1. Normalise

`NM 1st ed Charizard-VMAX!` → `first edition charizard vmax`. Rule-based:
casefold, punctuation to separators, then the pack's own abbreviation dictionary,
longest phrase first. Both the raw and normalised forms are stored — the raw one
is what the user sees echoed back, the normalised one is what the index and the
matcher use.

An LLM normaliser is available behind the same interface for messy free-text
(`src/whmatch/matching/llm.py`). It is **off by default**, never sees a
candidate *pair*, runs at most once per distinct string on cache miss, and
degrades to rules on any failure. Cost is the binding constraint in the LLM
entity-matching literature, so there are four independent brakes: the feature
flag, a messiness test, two cache layers, and a per-minute token bucket.

### 2. Block

Candidate generation is a single indexed query: same guild, same category,
opposite side, still active, not expired, different poster, and `name_norm %
:query` — pg_trgm's similarity operator, answered by a
`GIN (name_norm gin_trgm_ops)` index.

`whmatch.matching.similarity.trigrams` reproduces `show_trgm`'s tokenisation
exactly, so an in-process score and a Postgres `similarity()` call agree. That
is load-bearing: blocking runs in SQL and re-scoring runs in Python, and a
divergence would silently drop candidates rather than fail.

### 3. Score

Each surviving pair is scored field by field, summing log-likelihood ratios:

```
agree    →  log2( m / u )
disagree →  log2( (1-m) / (1-u) )
```

`m` = P(field agrees | truly a match), `u` = P(field agrees | not a match).
Packs state a `weight` — how many **bits of evidence** full agreement is worth —
and `u` is derived as `u = m / 2**weight`.

Three deliberate departures from the 1969 paper:

- **Partial agreement.** A price 3% over a ceiling is neither agreement nor
  disagreement, so comparators return a score in [0, 1] and the field's weight
  is interpolated between the two extremes.
- **Gates.** Some disagreements are dispositive regardless of the rest — wrong
  game, price far outside the buyer's band. They short-circuit the pair.
- **Missing data carries no evidence.** A field left blank contributes exactly
  zero bits rather than counting as disagreement.

### 4. Threshold

The summed bits plus the prior log-odds give a posterior P(match), compared
against two thresholds:

| Posterior | Decision | What happens |
| --- | --- | --- |
| ≥ `auto_notify` | match | Both sides get a DM. |
| ≥ `possible_match` | possible | The new poster is asked to confirm. |
| below | non-match | Recorded, nobody is disturbed. |

**Every evaluation is recorded**, including non-matches. Tuning weights means
studying near-misses, and a threshold you cannot measure is one you cannot move.
Each answer to a confirm prompt is stored on `match_events.human_verdict` —
labelled data — and `/report-activity thresholds` reads it back as a precision
curve per score band.

### 5. Notify

The match row and its notifications are written **in the same transaction**.
Writing a match and sending a DM touch two systems that cannot commit together;
staging the intent in an `outbox` table inside the match's own transaction and
letting a separate relay deliver it converts that into at-least-once delivery.
At-least-once means duplicates are possible, so `outbox.idempotency_key` is
unique and re-enqueueing the same logical notification is a no-op.

Delivery walks **DM → private thread → channel ping**. A DM is right for a
match; many users have DMs from server members closed and Discord answers that
with `403`. The channel rung deliberately posts almost nothing — a mention and
"you have a match, open your DMs" — because falling back must not turn a private
notification into a public one.

---

## Writing a niche pack

A pack is a JSON document. No migration, no engine change. See
[docs/NICHE_PACKS.md](docs/NICHE_PACKS.md) for the full authoring guide,
including how to choose weights (the one thing that is easy to get wrong).

```jsonc
{
  "category": "vinyl-records",
  "display_name": "Vinyl Records",
  "abbreviations": { "og": "original", "rp": "repress", "vg+": "very good plus" },
  "name": { "weight": 6.0, "m_probability": 0.99, "gate_below": 0.45 },
  "price": { "weight": 1.5, "gate": true, "tolerance_pct": 0.15 },
  "attributes": [
    { "key": "pressing", "label": "Pressing", "mode": "exact", "weight": 1.5,
      "choices": ["Original", "Repress", "Reissue"] },
    { "key": "sleeve_grade", "label": "Sleeve", "mode": "ordinal", "weight": 1.2,
      "comparison": "want_at_least", "tolerance": 1.0,
      "choices": ["Poor", "Good", "Very good", "Near mint", "Mint"] }
  ],
  "thresholds": { "auto_notify": 0.9, "possible_match": 0.6,
                  "prior_match_probability": 0.15 }
}
```

Drop it in `src/whmatch/packs/builtin/`, run `python -m whmatch.seed --packs`,
then `/config category vinyl-records`.

Three bundled packs: `gaming-items`, `collectibles-graded`, `freelance-gigs`.

---

## Trust, safety and policy

Reputation is **one number**: trades both parties separately confirmed. That is
a deliberate restriction. Resnick & Zeckhauser found eBay feedback was left over
half the time and was "almost always positive" — negatives from ~0.5% of sellers
and ~1.2% of buyers — with buyer and seller scores highly correlated, which
points at reciprocation and retaliation rather than independent judgement. Cabral
& Hortaçsu measured the stakes: a seller's first negative swings weekly sales
growth from +7% to −7%, and subsequent negatives arrive 25% faster. So there are
no ratings and no free-text feedback to retaliate through, confirmations are
**double-blind** (neither answer is revealed until both are in), and the counter
only moves when both say yes.

Also built in: account-age and per-user rate limits, an active-listing cap, a
scam-warning footer on every match DM (per-pack, so a category with a known
fraud pattern can sharpen it), a report button on every match, guild-scoped
moderation, and a prominent **no-escrow** disclaimer.

**Policy posture.** Discord's Community Guidelines prohibit using the platform
to "promote, coordinate, or execute financial scams", and the Developer Policy
requires an in-app reporting mechanism. This bot is post-and-match only: it never
custodies funds or items, never brokers a payment, and rejects listings matching
the pack's prohibited-terms list (account and credential sales by default). The
`gaming-items` pack additionally warns that selling in-game items for real money
usually breaks the game's own terms.

**No scraper.** The seeder loads only a file the operator supplies, and every
record must carry a `source`. Post-*hiQ* the CFAA is a weaker barrier to scraping
public pages than it once was, but that case turned on breach of contract — a
site's terms of use can create liability where the CFAA does not reach. "Publicly
visible" is not "cleared to use". Prefer an official API or written permission,
per source.

**Privacy.** Only Discord user IDs and the listing content needed to match are
stored — the bot does not request `MESSAGE_CONTENT` and cannot read chat.
Listings expire on a clock and are then hard-deleted, `/forget-me` erases
immediately and irreversibly, and `/my-data` exports. The analytics rollup
(`daily_stats`) holds no user identifiers, which is what lets a server's activity
report keep working after someone erases themselves. See
[docs/PRIVACY.md](docs/PRIVACY.md).

This is a description of the implementation, not legal advice.

---

## Operations

```
GET /metrics   Prometheus text format
GET /healthz   process liveness
GET /readyz    liveness + database reachability (503 when the DB is gone)
```

Instruments are grouped by the four golden signals:

| Signal | Metrics |
| --- | --- |
| latency | `whmatch_interaction_latency_seconds`, `whmatch_match_latency_seconds`, `whmatch_delivery_latency_seconds` |
| traffic | `whmatch_interactions_total`, `whmatch_listings_created_total`, `whmatch_match_events_total` |
| errors | `whmatch_errors_total`, `whmatch_outbox_failed_total`, `whmatch_discord_invalid_responses_total` |
| saturation | `whmatch_outbox_backlog`, `whmatch_db_pool_in_use`, `whmatch_active_listings`, `whmatch_invalid_request_budget_used` |

Logs are JSON on stdout with a correlation ID per interaction, so a handler, the
match pass it triggered, and the outbox rows it staged share one trace key.

**Watch `whmatch_invalid_request_budget_used`.** Cloudflare temporarily bans an
app that emits 10,000 invalid (401/403/429) responses in 10 minutes, and a bot
that DMs strangers collects 403s in bulk. The relay tracks them in a rolling
window and stops dialling out at a configurable budget well under that ceiling.

### Scale

Single process, in-process matcher, `FOR UPDATE SKIP LOCKED` on the outbox as
the consumer group. A message queue is premature here — the outbox table *is*
the queue. Prepare sharding before 2,500 guilds (Discord requires it there; DM
events route only to shard 0).

---

## Testing

```bash
pytest tests/unit            # pure logic, no DB, no network
pytest -m integration        # needs WHMATCH_TEST_DATABASE_URL
pytest                       # everything available
```

The pyramid is wide at the bottom by construction: normalisation, similarity and
scoring are pure functions with no database, no Discord and no clock, so the
matcher can be tested exhaustively for the cost of a function call. Integration
tests need a real Postgres — pg_trgm, `ON CONFLICT`, `SKIP LOCKED` and JSONB
containment have no meaningful stand-in — and skip cleanly when
`WHMATCH_TEST_DATABASE_URL` is unset.

`tests/unit/test_scoring.py` ends with a labelled scenario table over the shipped
packs. Treat it as the calibration contract: it is what stops a weight tweak from
quietly turning "Charizard VMAX" and "Blastoise VMAX" back into an automatic
match.

`dpytest` is used where it can be — it is officially "in its infancy" and does
not simulate application commands — so the command layer is additionally covered
by direct tests against stub interactions.

---

## Rollout

**Stage 0 — one community, one pack.** Seed the scarce side by hand from
rights-cleared listings and recruit that server's admin as a design partner.
Move on when matches fire daily without manual seeding — that is the atomic
network tipping point, and nothing before it generalises.

**Stage 1 — more packs, more servers.** Externalise categories, turn on
reputation and admin analytics, tune thresholds from `/report-activity
thresholds` rather than from intuition.

**Stage 2 — scale and monetise.** A real queue only if outbox backpressure
demands it; sharding before 2,500 guilds. `src/whmatch/premium.py` holds a
Premium Apps stub (SKU/entitlement gating), disabled by default: with
monetisation off every guild gets the unlimited tier, because a disabled paywall
must not quietly become a degraded free tier.

**Stop and get review if** the bot ever custodies funds or items, or starts
facilitating real-money trading.

---

## Layout

```
src/whmatch/
  config.py logging_config.py metrics.py db.py models.py enums.py errors.py
  packs/        schema.py registry.py validation.py builtin/*.json
  matching/     normalize.py similarity.py scoring.py blocking.py engine.py llm.py
  outbox/       repository.py relay.py
  services/     listings.py matches.py reputation.py moderation.py
                analytics.py privacy.py guilds.py ratelimit.py
  bot/          client.py delivery.py embeds.py views.py parsing.py cogs/
  premium.py tasks.py seed.py __main__.py
migrations/     Alembic revisions
docs/           NICHE_PACKS.md PRIVACY.md TERMS.md
```

## Licence

MIT.
