# Form 4 cluster feed (v1.2.2)

A second weekly job next to the market series. It reads SEC's daily form index, opens every Form 4, keeps **open-market purchases (transaction code P)**, and flags issuers where **two or more insiders bought within 14 days**. Each cluster gets its market cap (price x shares outstanding) and the date of its last 10-Q/10-K/20-F/40-F.

| File | What it is |
|---|---|
| `data/insider-block.md` | Paste-ready table for the brief and the terminal's "insider filings first" rule |
| `data/insider-clusters.csv` | This window's clusters |
| `data/insider-purchases.csv` | Every code-P purchase seen, one row per transaction (the base-rate record for the AEM S4 study) |
| `data/form4-state.json` | The last EDGAR index day processed |

## One-time setup: the SEC secret

SEC's fair-access policy requires automated requests to identify themselves. Add a repository secret:

**Settings → Secrets and variables → Actions → New repository secret**, name `SEC_USER_AGENT`, value like `Weekly-Brief yourname@example.com`.

It lives only in the secret. It is never in the code, never printed, and the script stops before making any request if it is missing or has no e-mail address.

Then: **Actions → Weekly insider clusters (Form 4) → Run workflow → tick dry run.** The Self-test step should print `74/74 checks passed`. The first real run reaches back 14 days.

## Rules built in

- **Two scheduled starts (v1.2.2):** Saturday 05:47 and 12:17 Bangkok time; GitHub often runs them hours late. SEC builds Friday's index from 22:00 New York time (10:00 Bangkok in winter, 09:00 in summer), so the first start can be too early for it. The second reads what is still missing. A scheduled start with nothing to add leaves every file alone; a run started by hand always rebuilds the block, for example after a change to the watch list.
- At most 8 requests a second (SEC's limit is 10). Form 4 volume is roughly 1,000 a business day, so a weekly run reads about 5,000 filings in 10-15 minutes; the first run about twice that.
- Code P with "acquired" only. Sales, option exercises (M), gifts at zero price and the derivative table are ignored.
- 4/A amendments are skipped (they restate earlier filings). Joint filers count once: the first reporting owner listed.
- An index day is processed once. **Days without an index (v1.2.1):** a day is passed only once a later day's index exists. Weekends pass silently; a weekday passed this way (a US holiday, or a gap at SEC) is logged, named in the block and not asked for again. With nothing newer the walk stops, however old the day is, and the next run asks again. Until v1.2, any missing day older than two days counted as a holiday: on 12 December 2026 SEC had no index for 7-10 December, and 7-9 December were passed unread. v1.2.1 sets the saved day back to 4 December once, so the next run reads them.
- When a run stops early for any reason (missing index, server error, rate limit, time budget), the block says how far the filings are complete (v1.2.1).
- A missing daily index (weekend, holiday) comes back from SEC's S3 storage as a 403 `AccessDenied` XML error, not a 404. The script reads that as "no file", not as a refusal.
- A 403 on the **first** request means the secret is missing or rejected: the run stops, writes nothing, and prints the start of SEC's reply (the User-Agent blanked out) so the log shows why.
- A 403 **later** in the run is SEC's per-IP rate limit (shared with other users of the runner's address): the run saves every finished day and the next run continues.
- **Time budget (v1.1):** the walk stops itself after 40 minutes (`FORM4_BUDGET_MIN`) at a day boundary and commits what it finished, so a long catch-up spreads over several runs instead of hitting the job timeout. One kept-alive connection to SEC instead of a new one per request.
- Each filing is counted once. The daily index lists it under the issuer's and under every insider's folder, so filings are matched by accession number, not by path.
- Blank beats wrong: market cap or results date stay blank if a source does not answer. Market cap is also blank for 20-F/40-F filers, whose US price is usually per ADR while the share count is ordinary shares.

## v1.2: checks on every buy

A code-P line is not always an open-market buy. v1.2 reads what each purchase points to and flags it, without dropping it from any total:

- **Footnotes and remarks:** distributions (from a trust or fund, in kind, pro rata), gifts and private transfers, private placements and purchase agreements, purchases directly from the issuer, IPO and other offerings, and plan purchases (ESPP, 401(k), dividend reinvestment, deferred compensation). A footnote counts only for the transactions that reference it; the filing's remarks count for all of them.
- **Security:** a title that is not common stock (preferred, notes, debentures, warrants, units, rights) is flagged. "Common Units" and "Ordinary Shares" count as common.
- **Repeat reports:** the same trade (day, shares and price) arriving in a second filing is flagged as a possible repeat; the first filing keeps it. This catches one purchase reported by two filers, which would otherwise count as two insiders.
- **New columns, all at the end:** `security` and `flags` in `insider-purchases.csv` (`none` = checked and clean; blank = recorded before v1.2, never checked); `clean_insiders`, `flagged_buys`, `unchecked_buys`, `flags` and `watch` in `insider-clusters.csv`. The block adds one checks line and a table of the clusters that carry a flag or a watch-list match.
- **Optional private watch list:** add a repository secret `WATCH_LIST` with one ticker or company name per line (commas also work). A cluster whose ticker, or whose company name with legal suffixes removed, matches exactly gets `watch = yes`; "Acme Corp" matches "ACME, INC." but not "Acme Industries". The list is never stored in the repo or printed. A match does show in the public outputs, so build the list from public sources only. Without the secret the column stays blank.

```bash
python form4.py --selftest   # 74 checks, offline
python form4.py --dry-run    # needs SEC_USER_AGENT; writes nothing
python form4.py --if-new     # the scheduled starts: writes only if there is something to add
```

A cluster is a lead, not a signal. The terminal still applies its gates (filings, 10x arithmetic, V7) before anything is scored.
