# Getting the bot running in a Discord server

Roughly ten minutes. The database side is already done if you ran the local
setup; if not, see "Database" at the bottom.

> **Never paste your bot token into a chat, an issue, a screenshot or a
> commit.** It is a full credential — anyone holding it can act as your bot.
> It belongs in `.env` (gitignored) and nowhere else. If it ever leaks, hit
> **Reset Token** immediately; that invalidates the old one.

---

## 1. Create the application

1. Go to <https://discord.com/developers/applications> and click **New
   Application**. Name it whatever the bot should be called.
2. Open the **Bot** tab.
3. **Privileged Gateway Intents — leave all three OFF.**
   `MESSAGE CONTENT`, `SERVER MEMBERS` and `PRESENCE` should all stay
   disabled. This bot deliberately needs none of them: slash commands hand it
   typed values directly, so it never reads your messages. Leaving them off
   also means you never need intent approval, whatever size it grows to.
4. Optional but sensible while you're setting up: turn **Public Bot** off, so
   only you can invite it.

## 2. Get the token

**Bot** tab → **Reset Token** → **Copy**.

Open `.env` in the project root and replace the placeholder:

```ini
DISCORD_TOKEN=paste-the-token-here
```

No quotes, no trailing spaces. A token looks like three dot-separated chunks:
`MTIzNDU2Nzg5MDEyMzQ1Njc4.GaBcDe.FgHiJkLmNoPqRs...`

If it's short and all digits, you copied the **Application ID** instead.

## 3. Invite it to your server

**OAuth2 → URL Generator**:

- **Scopes**: `bot` **and** `applications.commands` (both — without the second
  one the slash commands never appear)
- **Bot Permissions**: `View Channels`, `Send Messages`, `Embed Links`,
  `Create Private Threads`, `Send Messages in Threads`

Or skip the generator and use this directly, replacing `YOUR_APP_ID` with the
Application ID from the **General Information** tab:

```
https://discord.com/api/oauth2/authorize?client_id=YOUR_APP_ID&permissions=343597403136&scope=bot%20applications.commands
```

Open it, pick your server, authorise.

**Why those permissions:** the first two are for the channel-ping fallback when
someone has DMs closed; the thread ones are for the private-thread fallback.
The bot needs no moderation powers of its own — `/moderate` is gated on the
*user's* Discord permissions, not the bot's.

## 4. Make commands appear instantly

Global slash commands can take up to an hour to propagate. While setting up,
pin them to one server instead:

1. Discord → **Settings → Advanced → Developer Mode** on.
2. Right-click your server's icon → **Copy Server ID**.
3. In `.env`, uncomment and fill in:

   ```ini
   WHMATCH_DEV_GUILD_ID=123456789012345678
   ```

Commands then register to that server immediately on startup. Remove the line
when you want them available everywhere.

## 5. Run it

```powershell
.\run-local.ps1
```

That starts PostgreSQL if it isn't already up, then the bot. You should see:

```
bot.ready  user=YourBot#1234  guilds=1  packs=['collectibles-graded', 'freelance-gigs', 'gaming-items']
commands.synced  scope=guild  count=...
```

Stop with `Ctrl+C`. Stop the database with `.\run-local.ps1 -StopDb`.

Without the script: `python -m whmatch` (the database must already be running).

### If it doesn't start

The exit code tells you which kind of problem it is:

| Code | Meaning | Fix |
| --- | --- | --- |
| 2 | Configuration is invalid | The message names the field |
| 3 | Discord rejected the token | Re-copy it; a **Reset Token** invalidates the old one |
| 4 | Database unreachable or unmigrated | `.\run-local.ps1 -Migrate` |
| 5 | A privileged intent was demanded | Turn all three off in the portal |

## 6. Set it up in the server

In your server, as someone with **Manage Server**:

```
/config category category:collectibles-graded
```

Then anyone can post:

```
/have item:Charizard VMAX Alt Art price:240
/want item:Charizard VMAX Alt Art price:250
```

Leave `details:` blank and a form pops up for that category's attributes
(condition, grader, grade…). Or pass them inline:

```
/have item:Charizard VMAX price:240 details:condition=Near mint; grader=PSA; grade=9
```

`/details-help` lists the fields for a category.

### Testing matches on your own

The bot never matches you with yourself, so you need two accounts — or ask a
friend. Two useful settings are already relaxed in your `.env`
(`WHMATCH_MIN_ACCOUNT_AGE_HOURS=0`, a higher command rate) so a fresh alt isn't
blocked.

**Make sure both accounts allow DMs from server members**, or matches land in
the fallback path instead: Server → **Privacy Settings** → *Direct Messages*.

### Worth trying

- `/report-activity summary` — activity, match rate, score distribution
- `/report-activity thresholds` — every answer to a "possible match?" prompt is
  labelled data; this reads it back as a precision curve per score band
- `/about`, `/my-data`, `/forget-me` — the privacy surface
- `http://127.0.0.1:9090/metrics` — the four golden signals

## 7. Before letting anyone else in

- Fill in `docs/PRIVACY.md` and `docs/TERMS.md`, host them, and point
  `WHMATCH_TERMS_URL` / `WHMATCH_PRIVACY_URL` / `WHMATCH_SUPPORT_URL` at them.
  `/about` shows those links, and the Developer Policy expects a reporting
  path and user support to exist.
- Set `WHMATCH_MIN_ACCOUNT_AGE_HOURS` back to something real (72 is the
  default) — throwaway accounts are the main scam vector in item trading.
- Set `WHMATCH_LOG_JSON=true` and `WHMATCH_ENVIRONMENT=production`.
- Move off the local throwaway database (below).

---

## Database

Already created, migrated and seeded at
`postgresql+psycopg://postgres@127.0.0.1:5433/whmatch`.

That cluster is a **local throwaway**: trust authentication, no password, bound
to `127.0.0.1`. Fine for developing on your own machine, not for anything
real. For a live deployment use a managed Postgres 16 (Fly, Railway, Neon,
Supabase, RDS), make sure `pg_trgm` is available, and:

```bash
export DATABASE_URL='postgresql+psycopg://user:pass@host:5432/whmatch'
alembic upgrade head
python -m whmatch.seed --packs
```

Or use the bundled `docker-compose.yml`, which does all of it.

### Seeding a new community

Cold start is what actually kills marketplaces, so seed the scarce side by hand
before promoting the bot:

```bash
python -m whmatch.seed --listings seed/my-community.json --guild <id> --dry-run
python -m whmatch.seed --listings seed/my-community.json --guild <id>
```

Every record needs a `source` documenting where it came from and that you may
use it — see `seed/example.json`. There is deliberately no scraper.
