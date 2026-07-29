# Privacy policy — template

> **This is a template, not a published policy, and not legal advice.** Fill in
> the bracketed fields, have it reviewed for your jurisdiction and your users,
> and host it at the URL you set in `WHMATCH_PRIVACY_URL`. GDPR and CCPA/CPRA
> applicability depends on who your users are and where you operate.

**Operator:** [name] · **Contact:** [email] · **Last updated:** [date]

---

## What is collected

Only what matching requires:

| Data | Why | Kept |
| --- | --- | --- |
| Your Discord user ID | To match you and to send the result | Until the listing is deleted, or `/forget-me` |
| Server (guild) ID | Matching is scoped to one server | As above |
| Listing content — item name, price, quantity, notes, category attributes | This *is* the thing being matched | Until expiry + the retention window, or `/forget-me` |
| Match records — which two listings, the score, per-field contributions | To avoid re-notifying, and to tune thresholds | Deleted with either listing |
| Confirmed-trade count | The reputation signal | Until `/forget-me` |
| Reports you file or receive | Moderation | Until `/forget-me` |

**Not collected.** The bot does not request the `MESSAGE_CONTENT` privileged
intent and **cannot read your messages**. It receives only the values you type
into a slash command. It does not collect email addresses, payment details, IP
addresses, or any special-category data, and it does not read message history.

## Why (lawful basis, where GDPR applies)

Legitimate interest in operating a matching service you chose to use, and
performance of that service at your request. You provide listing content
voluntarily by running a command.

## Retention

- An active listing lives until it expires (default 14 days, per-server
  configurable) or you cancel it.
- Expired, cancelled and completed listings are **hard-deleted** after the
  retention window (default 30 days). Deleted, not flagged.
- Delivered notifications are purged on the same schedule; their payloads
  duplicate listing content and would otherwise outlive it.
- Deleting a listing cascades to its match records and pending notifications.

## Your controls

| Command | Effect |
| --- | --- |
| `/mylistings` | See what is currently held about you |
| `/cancel` | Remove one listing |
| `/my-data` | Download everything held about you in this server, as JSON |
| `/forget-me` | **Permanently delete** your listings, match history, pending notifications, trade confirmations, reports and reputation |
| `/forget-me everywhere:true` | The same, across every server |

`/forget-me` is immediate and irreversible. Your confirmed-trade count returns
to zero and cannot be restored.

## What survives erasure, and why

Daily activity totals per server and category — how many listings were posted,
how many matches fired. These contain **no user identifiers**, are never linked
back to an individual, and cannot be. They exist so a server's activity report
keeps working after someone erases themselves.

## Sharing

Nothing is sold, and nothing is shared with advertising networks or data
brokers. Data is shared only:

- with **other users**, when a match fires: your counterparty sees your listing
  content, your Discord handle, your account age and your confirmed-trade count;
- with **server moderators**, when a report names you;
- with the **hosting and database providers** [name them] that run the service;
- where **legally required**.

## Security

Traffic to Discord and to the database is encrypted in transit. Credentials are
held in environment variables and never in the codebase. Database access runs
under a least-privilege role. Data minimisation is itself a security control:
what was never collected cannot be breached.

## Trading risk

**This bot introduces people. It does not hold funds or items, provides no
escrow, and cannot recover anything from a trade that goes wrong.** Reputation
counts trades both parties separately confirmed; it is a signal, not a
guarantee. Never share passwords, login links or 2FA codes with a counterparty.

## Children

Discord requires users to be 13+ (or the higher local minimum). This service is
not directed at children below that age.

## Changes

Material changes will be announced through [channel] at least [N] days before
they take effect.

## Contact

[email]. Where GDPR applies, you may request access, correction, erasure,
restriction, portability or object to processing — `/my-data` and `/forget-me`
serve the first three immediately — and you may complain to your local
supervisory authority.
