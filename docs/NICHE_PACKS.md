# Writing a niche pack

A niche pack is a JSON document that teaches the matcher a new category. It is
**configuration, not code**: no migration, no engine change, no deploy beyond
loading the file.

```bash
# 1. Write src/whmatch/packs/builtin/<category>.json
# 2. Install it
python -m whmatch.seed --packs
# 3. Turn it on in a server
/config category <category>
```

Validation happens at load time, and a broken pack is skipped with a loud log
rather than taking the process down — one bad category must not stop the other
nine from matching.

---

## The one thing that is easy to get wrong

**Weights are bits of evidence, and low-cardinality fields deserve almost none.**

Each field's `weight` is how many bits of evidence *full agreement* contributes:

```
weight = log2(m / u)

m = P(this field agrees | the two listings really are the same thing)
u = P(this field agrees | they are NOT the same thing)
```

The trap is `u`. It is not "how often is this field the same across all
listings" — it is **how often it is the same among the pairs that already
survived blocking**. Blocking has already forced the same guild, the same
category, and a similar name. So in a server that trades one game, `game`
agrees on essentially *every* candidate pair, matching and non-matching alike.
Its `u` is ~1, so its weight is ~0. It belongs as a `gate`, not as evidence.

Give a gate field a large weight and you get the classic failure: two
*different* items with identical metadata outscore the fact that their names
don't match, and the bot confidently introduces someone to the wrong card.

The recipe:

1. Ask **"of the pairs that reach the scorer and are *not* matches, what
   fraction agree on this field?"** That is `u`.
2. Set `weight = log2(0.95 / u)`.

| Field | Realistic `u` | Weight |
| --- | --- | --- |
| Item name, exact | 0.01 – 0.05 | 4.5 – 6.5 |
| High-cardinality text (set, edition) | 0.15 | ~2.5 |
| A 5-to-8 value choice, evenly used | 0.35 | ~1.4 |
| A boolean, or a choice with one dominant value | 0.75 | ~0.3 |
| A gate field (game, platform in a single-game server) | ~1.0 | ~0 — **gate it instead** |

A sanity check the test suite enforces: the name's weight should be at least
half the sum of everything else. The name is the identifier; if the
corroborating fields can outvote it, the model is no longer answering "are these
the same item?"

### `m_probability`, and why the name's is higher

`m` bounds how damning *disagreement* can be: the disagreement weight tends to
`log2(1 - m)`. At the default `m = 0.95`, no field can ever contribute more than
about −4.3 bits, however large its weight.

That is right for a noisy attribute. It is wrong for the name — two listings for
the same item essentially always agree on the name — so `NameConfig.m_probability`
defaults to **0.99**, which lets name disagreement carry ~−6.6 bits and
genuinely veto a pair.

---

## Structure

### Top level

| Key | Meaning |
| --- | --- |
| `category` | kebab-case slug, the primary key |
| `display_name` | shown to users |
| `version` | bump when you change the vocabulary; it invalidates the LLM cache |
| `description` | one line, also given to the LLM normaliser |
| `abbreviations` | `{"nm": "near mint"}` — expanded longest-phrase-first |
| `stopwords` | dropped during normalisation, unless that would empty the name |

### `name`

| Key | Default | Meaning |
| --- | --- | --- |
| `weight` | 6.0 | bits of evidence for a fully agreeing name |
| `m_probability` | 0.99 | see above |
| `blocking_threshold` | 0.30 | pg_trgm floor for a candidate to be considered |
| `trigram_weight` / `token_weight` / `jaro_winkler_weight` | 0.45 / 0.40 / 0.15 | must sum to 1.0 |
| `token_inner_floor` | 0.75 | a token pair below this contributes nothing |
| `disagreement_below` | 0.40 | blended similarity under this counts as full disagreement |
| `gate_below` | 0.0 | hard reject under this *mapped* agreement (0 disables) |

Raise `blocking_threshold` if the matcher is scoring too many candidates per
listing (watch `whmatch_candidates_scored`). Lower it if obvious matches are
being missed entirely — that means they never reached the scorer.

### `price`

Asymmetric on purpose: a HAVE's price is what it costs, a WANT's is the most
that poster will pay. At or under the ceiling is full agreement; above it,
agreement decays across `max(absolute_tolerance, tolerance_pct × ceiling)`.

Set `gate: true` when a price far outside the band should disqualify the pair
outright. It usually should: two listings for the same card at 4× the buyer's
budget *are* the same card, and telling them so is useless.

### `attributes`

| Key | Meaning |
| --- | --- |
| `key` | snake_case; the JSONB key |
| `label` | shown to users and matched by the `details:` parser |
| `description` | ≤100 chars (Discord's option-description limit) |
| `type` | `string` \| `number` \| `integer` \| `boolean` \| `string_set` |
| `mode` | `exact` \| `ordinal` \| `numeric` \| `set_overlap` \| `fuzzy` |
| `weight`, `m_probability` | see above |
| `required` | reject the listing if absent |
| `gate` | disagreement short-circuits the pair |
| `applies_to` | `both` \| `have` \| `want` |
| `prompt_on_command` | include in the modal (max 5 shown) |
| `choices` | fixed vocabulary; **ordered worst→best** for `ordinal` |
| `comparison` | `symmetric` \| `want_at_least` \| `want_at_most` |
| `tolerance`, `tolerance_pct` | width of the partial-agreement band |
| `overlap` | `want_coverage` (default) \| `jaccard` |

**`want_at_least` vs `symmetric`** is the distinction that matters most. A
buyer asking for "Near mint or better" should be perfectly happy with Mint —
`want_at_least` gives that full agreement, `symmetric` would penalise it.

`want_coverage` answers "what fraction of what the client asked for does this
person offer?", which is what a freelance brief means. `jaccard` treats the two
sets as peers.

### `thresholds`

| Key | Default | Meaning |
| --- | --- | --- |
| `auto_notify` | 0.90 | posterior at or above which both sides are DMed |
| `possible_match` | 0.60 | posterior at or above which the poster is asked |
| `prior_match_probability` | 0.15 | P(match) among pairs that survived blocking |

The prior is **not** the prior over all pairs in the table. Blocking has already
discarded the obvious rubbish, so it is the share of *plausible-looking*
candidates that are real. 0.15 suits a small, active community; lower it in a
very large or very noisy one.

### `validation` and `safety`

`validation` sets name/price/quantity bounds and `prohibited_terms` — a
case-insensitive substring list checked against the name and notes, defaulting
to account and credential sales. Invisible characters are stripped before the
check, so a zero-width joiner cannot smuggle a term past it.

`safety.scam_warning` is the footer on every match DM for this category. Sharpen
it where the category has a known fraud pattern.
`safety.discourage_real_money` adds a line about real-money trading breaking the
game's own terms.

---

## Tuning after launch

Do not guess twice. Every answer to a *possible match* prompt is stored on
`match_events.human_verdict` — labelled data — and `/report-activity thresholds`
reads it back as a precision curve per score band:

```
0.90-1.00   41 yes / 2 no   (95% correct)
0.80-0.90   18 yes / 3 no   (86% correct)
0.70-0.80    7 yes / 9 no   (44% correct)
```

A band that is mostly **yes** is a band your `auto_notify` threshold is
needlessly excluding — lower it. A band that is mostly **no** appearing above
your threshold means the weights are wrong, not the threshold.

Also read the score histogram in `/report-activity summary`. A pile of pairs
just below the threshold usually means one field is over-weighted.

---

## A worked example

```jsonc
{
  "category": "vinyl-records",
  "display_name": "Vinyl Records",
  "version": 1,
  "description": "Records traded between collectors. Condition and pressing drive the match.",

  "abbreviations": {
    "og": "original", "rp": "repress", "ri": "reissue",
    "vg+": "very good plus", "nm": "near mint", "ost": "soundtrack",
    "lp": "long play", "ep": "extended play", "180g": "180 gram"
  },
  "stopwords": ["the", "a", "record", "vinyl"],

  "name": {
    "weight": 6.0,            // u ≈ 0.015 — an artist+title is highly identifying
    "m_probability": 0.99,
    "blocking_threshold": 0.32,
    "gate_below": 0.45
  },

  "price": {
    "weight": 1.5,            // u ≈ 0.5 — half of random pairs clear a ceiling
    "gate": true,
    "tolerance_pct": 0.15,
    "absolute_tolerance": 3.0,
    "currency_label": "USD"
  },

  "attributes": [
    { "key": "pressing", "label": "Pressing", "mode": "exact",
      "weight": 1.5,          // u ≈ 0.35 — three roughly-even values
      "choices": ["Original", "Repress", "Reissue", "Unknown"] },

    { "key": "media_grade", "label": "Media condition", "mode": "ordinal",
      "comparison": "want_at_least", "tolerance": 1.0, "weight": 1.4,
      "required": true,
      "choices": ["Poor", "Fair", "Good", "Very good", "Very good plus",
                  "Near mint", "Mint"] },

    { "key": "sleeve_grade", "label": "Sleeve condition", "mode": "ordinal",
      "comparison": "want_at_least", "tolerance": 2.0, "weight": 0.6,
      "choices": ["Poor", "Fair", "Good", "Very good", "Near mint", "Mint"] },

    { "key": "label", "label": "Record label", "mode": "fuzzy",
      "weight": 2.0 },        // u ≈ 0.15 — high cardinality

    { "key": "ships_from", "label": "Ships from", "mode": "exact",
      "weight": 0.4 }         // u ≈ 0.75 — weak signal, still worth something
  ],

  "thresholds": { "auto_notify": 0.9, "possible_match": 0.6,
                  "prior_match_probability": 0.15 },

  "validation": {
    "name_min_length": 3, "name_max_length": 120, "max_price": 100000,
    "prohibited_terms": ["account for sale", "password", "cvv", "bootleg"]
  },

  "safety": {
    "scam_warning": "This bot introduces people — it never holds funds or items. Ask for a photo of the actual record with today's date, and treat pressure to pay by irreversible methods as a red flag."
  }
}
```

Full agreement totals ~13.4 bits, which against a 0.15 prior clears 0.9
comfortably. A wrong record with everything else identical fails the name gate
and is rejected outright.

---

## Checklist before you ship one

- [ ] Gate fields have weight ≤ 1.0.
- [ ] `name.weight` ≥ half the sum of every other weight.
- [ ] Ordinal `choices` run worst → best.
- [ ] Buyer-floor fields use `want_at_least`, not `symmetric`.
- [ ] No attribute has more than 25 `choices` while `prompt_on_command` is true.
- [ ] Every `description` is ≤ 100 characters.
- [ ] `prohibited_terms` covers this category's scam vector.
- [ ] `scam_warning` says something specific to this category.
- [ ] Add the pack to `tests/unit/test_scoring.py`'s scenario table with at
      least one true match, one near-miss, and one gate rejection.
