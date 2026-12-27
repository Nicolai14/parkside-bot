# parkside-bot

Telegram bot that tracks every PARKSIDE and PARKSIDE PERFORMANCE article on lidl.de and
reports when an article is as cheap as never before, including checkout-only campaigns
such as "Lidl Plus: -30% on selected PARKSIDE PERFORMANCE articles".

## How it works

- **Prices**: Lidl's public search API (`/q/api/search`, brand facet), ~900 articles, twice a day.
- **Campaigns**: header marketing banners and the PARKSIDE category page are scanned for
  campaign pages (`/c/<slug>/s<id>`). Their footnotes (`/n/disclaimer-text/<id>`) give the
  percentage and period, the page itself lists the eligible articles. The discount is applied
  to the article price to get the *effective* price.
- **History**: own daily snapshots, plus a one-off backfill from archive.org snapshots
  (`parkside_bot.backfill`), plus Lidl's crossed-out price (by law the lowest price of the
  previous 30 days).
- **Alert**: effective price today <= lowest price ever seen for that article, with at least
  `MIN_HISTORY_DAYS` of history. Each alert is sent once per price (again after 30 days).
- Articles are also grouped by model code without generation suffix (`PASSK 20-Li C4` and
  `B4`) so an older generation's lower price is mentioned.

Campaigns that cannot be parsed are reported to the chat; they can be added by hand with
`/coupon 30 performance bis 02.01.2027` (matches article titles containing the term).

## Commands

`/deals [term]`, `/tiefs`, `/preis <term>`, `/aktionen`, `/coupon`, `/coupon_weg <id>`,
`/watch <term>`, `/unwatch <term>`, `/watches`, `/scope 20v|performance|alle`, `/check`, `/status`.

## Run

```bash
cp .env.example .env   # set TELEGRAM_TOKEN
docker compose up -d --build
docker compose exec bot python -m parkside_bot.backfill --scope all   # once, takes ~1-2 h
```

The first chat that sends `/start` owns the bot unless `ALLOWED_CHAT_IDS` is set.

## Deploy

Push to `main`: GitHub Actions runs the tests and deploys to dashserv (`/root/parkside-bot`).

## Tests

```bash
python -m unittest discover -s tests
```
