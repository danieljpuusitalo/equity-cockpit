"""Equity cockpit - the one entry point.

    python cockpit.py run          full run: read, price, analyse, render, notify
    python cockpit.py run --quiet  same, but never message Telegram
    python cockpit.py refresh      re-price and re-render only; no Notion, no
                                   Telegram, nothing fetched that does not move
                                   intraday. Safe to run every half hour.
    python cockpit.py selftest     offline checks - does the wiring still hold?
    python cockpit.py doctor       what is stale, missing or drifting, in English
    python cockpit.py sync-notion FILE.json   load an Equity Log snapshot into cache

Design rule for this file: it orchestrates and it reports. Every decision worth
testing lives in analyse.py; every external boundary lives in sources.py.
"""
from __future__ import annotations

import re
import sys
import json
import math
import argparse
import subprocess
import datetime as dt

import config as C
import sources
import analyse
import activity
import exposure
import reporting
import indicators
import render
import notify
import performance

HEARTBEAT = C.STATE / "last_run.json"
# Deliberately a different file from HEARTBEAT. See refresh() for why the two
# must not be the same one.
REFRESH_BEAT = C.STATE / "last_refresh.json"
HISTORY = C.STATE / "history.jsonl"
# The lot book as of the last export that was genuinely new. This is the only
# memory the cockpit has of what it used to hold, and it is the only way a sale
# is ever visible: the export lists holdings, never transactions. See
# activity.py. It is NOT a heartbeat and must not be used as one - a run that
# refuses to compare still leaves it exactly as it was.
LOT_BOOK = C.STATE / "lot-book.json"


# ---------------------------------------------------------------- heartbeat

def read_heartbeat():
    if not HEARTBEAT.exists():
        return None
    try:
        return json.loads(HEARTBEAT.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None


def write_heartbeat(summary):
    C.STATE.mkdir(parents=True, exist_ok=True)
    HEARTBEAT.write_text(json.dumps(summary, indent=1, default=str),
                         encoding="utf-8")


def read_refresh_beat():
    if not REFRESH_BEAT.exists():
        return None
    try:
        return json.loads(REFRESH_BEAT.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None


def write_refresh_beat(summary):
    C.STATE.mkdir(parents=True, exist_ok=True)
    REFRESH_BEAT.write_text(json.dumps(summary, indent=1, default=str),
                            encoding="utf-8")


def read_lot_book():
    if not LOT_BOOK.exists():
        return None
    try:
        return json.loads(LOT_BOOK.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None


def write_lot_book(book):
    C.STATE.mkdir(parents=True, exist_ok=True)
    LOT_BOOK.write_text(json.dumps(book, indent=1, default=str),
                        encoding="utf-8")


def lot_activity(lots, positions, csv_date, csv_problems, persist):
    """What changed since the last export, and whether we could tell.

    Three rules live here rather than in activity.py, because all three are
    about this process rather than about the arithmetic:

    1. A BAD PARSE IS NEVER DIFFED. Against yesterday's book, a truncated or
       unreadable CSV reads as the entire portfolio having been sold. The
       module has its own backstop for the mass-exit shape, but the caller
       knowing the parse reported problems is the better signal and it comes
       first.
    2. THE FINDING OUTLIVES THE RUN THAT FOUND IT. Exports arrive days apart
       and runs happen twice a day, so the run that first sees a new export is
       the only one that can compute the diff. If the stored changes were not
       re-served, a sale would appear on the page for one run and then vanish,
       which is worse than never showing it. `stale` says which it is.
    3. ONLY A FULL RUN WRITES. A refresh re-reads the same local CSV and is
       welcome to display the finding, but the file that decides whether the
       next comparison happens is not a read-only mode's to advance.
    """
    previous = read_lot_book()
    current = activity.snapshot(lots, csv_date, positions)

    if csv_problems or not lots:
        why = (f"the export parsed with {len(csv_problems)} problem(s)"
               if csv_problems else "the export parsed to no lots at all")
        view = {"comparable": False, "changes": [], "stale": False, "n": 0,
                "reason": f"{why} - a bad read of this file is "
                          f"indistinguishable from having sold everything in it",
                "from_exported": (previous or {}).get("exported"),
                "to_exported": current.get("exported")}
        return view

    view = dict(activity.diff(previous, current))
    view["stale"] = False

    if view["comparable"]:
        if persist:
            write_lot_book({
                "exported": current["exported"],
                "previous_exported": (previous or {}).get("exported"),
                "at": dt.datetime.now().isoformat(timespec="seconds"),
                "changes": view["changes"],
                "positions": current["positions"]})
    elif previous and previous.get("exported") == current.get("exported"):
        # Rule 2. The stored changes still describe the most recent thing the
        # book actually did; what is not available is a NEW comparison.
        view["changes"] = previous.get("changes") or []
        view["from_exported"] = previous.get("previous_exported")
        view["to_exported"] = previous.get("exported")
        view["stale"] = True
    elif previous is None and persist:
        # Seed. Nothing is reported - there is nothing to report against - but
        # the next new export has something to compare itself to.
        write_lot_book({
            "exported": current["exported"],
            "previous_exported": None,
            "at": dt.datetime.now().isoformat(timespec="seconds"),
            "changes": [],
            "positions": current["positions"]})

    view["n"] = len(view["changes"])
    return view


def append_history(record):
    """Append-only. The one thing no portfolio product gives you: your own
    history, in a format you can still read when the product is gone."""
    C.STATE.mkdir(parents=True, exist_ok=True)
    with HISTORY.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, default=str) + "\n")


def read_history():
    """Every recorded run, oldest first. A line that does not parse is
    skipped, not fatal: one torn write must not blank the record."""
    rows = []
    if HISTORY.exists():
        for line in HISTORY.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def earnings_cache_leaks(cached, funds):
    """Which funds ended up in the earnings cache, and how many stocks are in it.

    A function rather than four lines inside selftest, because inline it was
    unfalsifiable and nobody noticed. It read the whole file, whose keys are
    `{"fetched", "symbols"}` - so the intersection with a set of tickers was
    empty by construction and the detail line said "2 stocks cached" on every
    run no matter what the cache held. Same shape as the bug class this repo
    keeps meeting: a check that always passes reads exactly like a check that
    found nothing wrong.
    """
    symbols = (cached or {}).get("symbols", {})
    return len(symbols), sorted(set(symbols) & set(funds))


# ------------------------------------------------------------------- health

def health(csv_age, csv_date, source_problems, mapping_findings,
           log_meta, last_run, mismatches=(), feeds=(), today=None):
    """One honest status for the whole machine.

    'ok' means every input is fresh and every mapping checks out. Anything
    else says so on the page rather than quietly rendering stale numbers.
    """
    today = today or dt.date.today()
    problems = []

    # Composition, earnings and multiples are counted onto the page and kept
    # out of here on purpose: one fund Yahoo will not break out is a coverage
    # figure, not a fault, and raising it would make the board permanently
    # amber over a vendor's ordinary gaps. That reasoning holds right up to
    # zero. A feed asked about eight funds that answers for none of them is not
    # thin, it is not answering - and on 2026-09-20 that exact state existed
    # (an emptied cache, read back in refresh mode) while the page printed
    # "All sources fresh". The difference between some and none is the whole
    # signal, so it is the only threshold here.
    for feed in feeds:
        if not feed["asked"] or feed["resolved"]:
            continue
        problems.append({
            "level": "critical", "key": f"feed-silent-{feed['name']}",
            "title": f"{feed['label']} answered for none of "
                     f"{feed['asked']} symbols",
            "detail": feed["detail"]})

    for problem in source_problems:
        problems.append({"level": "critical", "key": f"source-{hash(problem) & 0xffff}",
                         "title": "A data source failed", "detail": problem})

    for finding in mapping_findings:
        problems.append({"level": "critical",
                         "key": f"mapping-{finding['isin']}",
                         "title": f"{finding['ticker']} price mapping looks wrong",
                         "detail": finding["message"]})

    if csv_age is not None and csv_age > C.CSV_STALE_DAYS:
        problems.append({
            "level": "warning", "key": f"csv-stale-{csv_date}",
            "title": f"Nordnet export is {csv_age} days old",
            "detail": f"Exported {csv_date}. Units and cost basis are frozen at "
                      f"that date; any trade since then is invisible. Re-export "
                      f"'ostoerittain' from Nordnet into nordnet/ in the private "
                      f"equity-cockpit-private repo, same file names."})

    if last_run:
        try:
            gap = (today - dt.date.fromisoformat(last_run["at"][:10])).days
            if gap > C.RUN_STALE_DAYS:
                problems.append({
                    "level": "critical", "key": "run-stale",
                    "title": f"The cockpit had not run for {gap} days",
                    "detail": "The scheduled task is not firing. Check Task "
                              "Scheduler: task 'EquityCockpit'."})
        except (ValueError, KeyError, TypeError):
            pass

    if log_meta.get("problem"):
        problems.append({"level": "warning", "key": "notion-log",
                         "title": "Equity Log is not live",
                         "detail": log_meta["problem"]})

    # Where the board and the broker tell different stories about what is held.
    # These belong here rather than being appended by the caller, or the
    # headline counts fewer problems than the list actually holds.
    for issue in mismatches:
        blank = issue["kind"] == "blank"
        problems.append({
            "level": "warning", "key": f"held-{issue['ticker']}-{issue['kind']}",
            "title": (f"{issue['ticker']}: Held is blank on the board" if blank
                      else f"{issue['ticker']}: Notion and the broker disagree on Held"),
            "detail": issue["message"]})

    worst =("broken" if any(p["level"] == "critical" for p in problems)
             else "degraded" if problems else "ok")
    headline = {"ok": "All sources fresh",
                "degraded": (f"1 thing needs attention" if len(problems) == 1
                             else f"{len(problems)} things need attention"),
                "broken": "This page may be wrong"}[worst]
    detail = ("Nordnet export, live prices, FX and the Equity Log all answered."
              if worst == "ok" else
              "; ".join(p["title"] for p in problems))
    return {"status": worst, "headline": headline, "detail": detail,
            "problems": problems, "log_mode": log_meta.get("mode")}


# ---------------------------------------------------------------------- run

def run(quiet=False, verbose=True):
    """The full daily cycle: read everything, price it, tell Telegram."""
    return _cycle("full", quiet=quiet, verbose=verbose)


def refresh(verbose=True):
    """Re-price and re-render, nothing else.

    The daily run happens once, at 07:40, and Yahoo is ~15 minutes delayed even
    then - so by the afternoon the page shows a price eight hours old while
    looking exactly as authoritative as it did at breakfast. This closes that
    gap and touches nothing else: no Notion read, no Telegram pass, no fetch of
    anything that does not move intraday.

    What it deliberately does NOT do is write the run heartbeat or a history
    line. Both belong to the full cycle. A refresh that stamped `last_run.json`
    would keep the "the cockpit had not run for N days" check permanently
    satisfied while the daily task lay dead - the page would report a fresh
    board it had not actually read in a week. The heartbeat has to keep meaning
    the thing it is checked for.
    """
    return _cycle("refresh", quiet=True, verbose=verbose)


def _cycle(mode, quiet=False, verbose=True):
    started = dt.datetime.now()
    say = print if verbose else (lambda *a, **k: None)
    # One flag, read in four places. Everything that does not move between
    # 09:30 and 10:00 is served from the disk it was written to this morning.
    cached = mode == "refresh"

    lots, csv_problems = sources.nordnet_lots()
    positions = sources.positions(lots)
    csv_age, csv_date = sources.export_age_days(lots)
    say(f"  Nordnet: {len(lots)} lots -> {len(positions)} positions "
        f"(exported {csv_date}, {csv_age}d ago)")

    log_rows, log_meta = sources.equity_log(cached_only=cached)
    say(f"  Equity Log: {len(log_rows)} rows ({log_meta['mode']}"
        + (", not re-read" if cached else "") + ")")
    if log_meta.get("problem_raw"):
        # Printed, so it lands in run.log; the alert itself carries a sentence.
        print(f"  Equity Log live read failed: {log_meta['problem_raw']}")

    fx, fx_problems = sources.fx_rates()
    symbols = sorted({p["yahoo"] for p in positions if p["yahoo"]}
                     | {(r.get("Ticker") or "").strip() for r in log_rows})
    quotes, quote_problems = sources.quotes(symbols)
    say(f"  Prices: {len(quotes)}/{len(symbols)} symbols, "
        f"{len(fx)-1} FX pairs")

    history, history_problems, pulled = sources.price_history(
        symbols, cached_only=cached)
    say(f"  History: {len(history)}/{len(symbols)} symbols "
        f"({pulled} pulled from Yahoo, {len(history)-pulled} from cache)")

    # Reference series nobody holds: the FX pairs (for the book's EUR value on
    # past days) and the benchmark. Fetched through the same cache, and kept
    # out of `history`, which the page draws and cuts to a year for names not
    # held - the curve needs every day of them.
    ref_symbols = sorted(set(C.FX_PAIRS.values()) | {C.BENCHMARK["symbol"]})
    ref_history, ref_problems, ref_pulled = sources.price_history(
        ref_symbols, cached_only=cached)
    say(f"  Reference: {len(ref_history)}/{len(ref_symbols)} series "
        f"(FX pairs + {C.BENCHMARK['symbol']}; {ref_pulled} pulled)")

    # Multiples are a stock question. Funds are asked nothing - Yahoo returns
    # nothing for them anyway, and the coverage model judges them by weight.
    # Everything on the Equity Log is asked, held or not: the Log is the
    # research pipeline, and a name being researched is exactly when its P/E
    # matters.
    funda_symbols = sorted(
        {(r.get("Ticker") or "").strip() for r in log_rows
         if (r.get("Ticker") or "").strip()}
        | {p["yahoo"] for p in positions
           if p["yahoo"] and p["yahoo"] != "MISSING"
           and C.ASSET_CLASS.get(p["isin"], "stock") == "stock"})
    funda, funda_problems, funda_pulled = sources.fundamentals(
        funda_symbols, cached_only=cached)
    priced_funda = sum(1 for v in funda.values() if v.get("fields"))
    say(f"  Fundamentals: {priced_funda}/{len(funda_symbols)} symbols carry "
        f"multiples ({funda_pulled} pulled from Yahoo, "
        f"{len(funda)-funda_pulled} from cache)")

    # The exact inverse population to the one above: funds only. Asked through
    # a different yfinance accessor, cached in a different file, and asked at
    # all only because the ticker on a position row says nothing about what is
    # inside it - two of these trackers hold a name that is also held outright.
    comp_symbols = sorted({p["yahoo"] for p in positions
                           if p["yahoo"] and p["yahoo"] != "MISSING"
                           and C.ASSET_CLASS.get(p["isin"], "stock") == "fund"})
    comp, comp_problems, comp_pulled = sources.fund_composition(
        comp_symbols, cached_only=cached)
    with_comp = sum(1 for v in comp.values() if v.get("fields"))
    say(f"  Composition: {with_comp}/{len(comp_symbols)} funds broken out "
        f"({comp_pulled} pulled from Yahoo, {len(comp)-comp_pulled} from cache)")

    # Held stocks only, and deliberately not the whole Equity Log: this feeds a
    # calendar of what is coming against money actually at risk, and a name
    # being researched has no position to be exposed through. Funds are absent
    # because the endpoint 404s for them - measured, not assumed.
    earn_symbols = sorted({p["yahoo"] for p in positions
                           if p["yahoo"] and p["yahoo"] != "MISSING"
                           and C.ASSET_CLASS.get(p["isin"], "stock") == "stock"})
    earn, earn_problems, earn_pulled = sources.earnings(
        earn_symbols, cached_only=cached)
    with_earn = sum(1 for v in earn.values() if v.get("fields"))
    say(f"  Earnings: {with_earn}/{len(earn_symbols)} stocks have a reporting "
        f"record ({earn_pulled} pulled from Yahoo, "
        f"{len(earn)-earn_pulled} from cache)")

    holdings = analyse.value_holdings(positions, quotes, fx)
    # Money-weighted return off the live price, not the export-date figure
    # Nordnet ships in columns the parser asserts and then ignores.
    book_return = analyse.attach_returns(holdings, lots)
    mapping = analyse.price_sanity(holdings)
    watchlist = analyse.join_watchlist(log_rows, quotes, holdings)
    # Beside the recorded multiples, never over them. Must run before alerts(),
    # which reads the drift this computes.
    analyse.attach_fundamentals(watchlist, funda)
    mismatches = analyse.reconcile(watchlist)

    problems = list(csv_problems)
    problems += [f"FX {k}: {v}" for k, v in fx_problems.items()]
    # A missing price on a symbol with no public feed is expected, not a fault.
    known_missing = {p["yahoo"] for p in positions if p["yahoo"] is None}
    problems += [f"price {k}: {v}" for k, v in quote_problems.items()
                 if k not in known_missing]

    # Read once and used twice: health checks it for staleness, and the page
    # prints it so a refreshed price is never mistaken for a refreshed board.
    last_run = read_heartbeat()
    # Asked-versus-answered for the three feeds whose ordinary gaps are a
    # coverage figure rather than a fault. health() only speaks when a feed
    # answers for nothing at all; the counts themselves still go to the page.
    feeds = [
        {"name": "composition", "label": "Fund composition",
         "asked": len(comp_symbols), "resolved": with_comp,
         "detail": "Every fund came back without a breakdown. The sector and "
                   "look-through tables are running on the positions alone, so "
                   f"read them as the book's {len(comp_symbols)} fund lines "
                   "rather than what is inside them. Check state/"
                   "fund-composition.json, then run a full pass."},
        {"name": "earnings", "label": "The reporting calendar",
         "asked": len(earn_symbols), "resolved": with_earn,
         "detail": "No held stock has a reporting date. The calendar is empty "
                   "because nothing answered, not because nothing is due. "
                   "Check state/earnings.json, then run a full pass."},
        {"name": "fundamentals", "label": "Multiples",
         "asked": len(funda_symbols), "resolved": priced_funda,
         "detail": "Nothing on the Equity Log or in the book carries a P/E. "
                   "Every valuation figure on the page is the recorded one. "
                   "Check state/fundamentals.json, then run a full pass."},
    ]
    state = health(csv_age, csv_date, problems, mapping, log_meta,
                   last_run, mismatches, feeds)

    cover = analyse.coverage(holdings, watchlist)
    say(f"  Coverage: {len(cover['rows']) - cover['n_uncovered']}/"
        f"{len(cover['rows'])} monitored "
        f"({cover['n_stocks']} stocks by thesis, {cover['n_funds']} funds by "
        f"weight); EUR {cover['value_uncovered_eur']:,.0f} "
        f"({cover['pct_uncovered']:.0f}%) uncovered")

    exposures = exposure.look_through(holdings, funda, comp)
    say(f"  Exposure: {exposures['sectors']['n']} sectors covering "
        f"{exposures['sectors']['resolved_pct']:.0f}% of the book; "
        f"{exposures['names']['n']} names resolved "
        f"({exposures['names']['resolved_pct']:.0f}%), "
        f"{exposures['concentration']['effective_n']:g} effective positions")
    # Said out loud because it is the input to a decision nobody can make from
    # the position list: two funds filed under different themes can be drawing
    # on one pot of names, and a target weight argued from the bucket labels
    # would size two sleeves that are partly the same sleeve.
    ov = exposures["overlap"]
    if ov["pairs"]:
        worst = ov["pairs"][0]
        say(f"  Overlap: {ov['n_pairs']} fund pairs share a disclosed name, "
            f"{ov['n_substantial']} substantially; widest is {worst['a']} x "
            f"{worst['b']} on {worst['n_shared']} names, EUR "
            f"{worst['value_eur']:,.0f} ({worst['pct']:.1f}% of the book)")

    reports = reporting.book(holdings, earn, dt.date.today())
    cal = reports["calendar"]
    say(f"  Reporting: {cal['n']} prints in the next {cal['horizon_days']} days "
        f"({cal['n_soon']} inside a week, {cal['pct_ahead']:.0f}% of the book); "
        f"{cal['n_unknown']} without a scheduled date")

    # What the book did since the last export. Only a full run advances the
    # stored lot book; see lot_activity() for the other two rules.
    moves = lot_activity(lots, positions, csv_date, csv_problems,
                         persist=not cached)
    if moves["n"]:
        kinds = {}
        for change in moves["changes"]:
            kinds[change["kind"]] = kinds.get(change["kind"], 0) + 1
        say(f"  Activity: {moves['n']} change(s) between the "
            f"{moves['from_exported']} and {moves['to_exported']} exports ("
            + ", ".join(f"{v} {k}" for k, v in sorted(kinds.items())) + ")"
            + (" - carried from the last comparison, not recomputed"
               if moves["stale"] else ""))
    else:
        say(f"  Activity: no sales visible - {moves['reason'] or 'no change'}")

    alerts = analyse.alerts(watchlist, holdings, state, cover)
    # Appended rather than merged into analyse.alerts: those read the Equity
    # Log and the position file, this reads a vendor calendar. Keeping the two
    # sources of judgement apart is why a broken feed here cannot silence a
    # thesis alert there.
    alerts = alerts + reporting.alerts(reports)
    # Same argument once more. This one reads two exports against each other
    # and nothing else, and it is the only alert on the board that can be
    # raised by something Daniel did rather than by something the market did.
    alerts = alerts + activity.alerts(moves, watchlist)
    alerts = analyse.triage(alerts)

    perf = performance.build(
        lots, {p["isin"]: p["yahoo"] for p in positions}, history, ref_history,
        C.FX_PAIRS, C.BENCHMARK, holdings=holdings, recorded=read_history())
    all_ = (perf["periods"] or {}).get("ALL")
    say(f"  Performance: curve over {perf['n_included']}/{perf['n_lots']} lots "
        f"({perf['cost_covered_pct']}% of cost)"
        + (f" from {all_['from']}; benchmark "
           + (perf['benchmark']['absent'] or "present")
           if all_ else "; no curve"))
    data = render.payload(holdings, watchlist, alerts, state, fx, {
        "nordnet_export_date": csv_date,
        "nordnet_export_age_days": csv_age,
        "nordnet_files": sorted({lot["source_file"] for lot in lots}),
        "equity_log_mode": log_meta["mode"],
        "equity_log_age_days": log_meta.get("age_days"),
        "lots": len(lots),
        # A chart that is missing or a day old is cosmetic, not a data fault, so
        # it is counted here rather than raised into health.
        "history_symbols": len(history),
        "history_problems": len(history_problems),
        # Same reasoning as history: a name without multiples is a fund or a
        # thin listing, not a broken feed, so it is counted rather than raised.
        "fundamentals_asked": len(funda_symbols),
        "fundamentals_priced": priced_funda,
        "fundamentals_problems": len(funda_problems),
        # Same reasoning again: a fund Yahoo will not break out is a coverage
        # figure on the exposure tables, not a broken feed.
        "composition_asked": len(comp_symbols),
        "composition_resolved": with_comp,
        "composition_problems": len(comp_problems),
        "earnings_asked": len(earn_symbols),
        "earnings_resolved": with_earn,
        "earnings_problems": len(earn_problems),
        # 'full' read every source; 'refresh' re-priced and served the rest off
        # disk. The page shows which, because an intraday page is fresher in
        # exactly one respect and a reader has no way to tell from the numbers.
        "run_mode": mode,
        "last_full_run": (last_run or {}).get("at"),
    }, history=history, coverage=cover, book_return=book_return,
       indicators=indicators.snapshot_all(history), exposure=exposures,
       reporting=reports, activity=moves,
       lookthrough=exposure.inputs(funda, comp), performance=perf)

    over = data["overview"]
    day, alloc = over["day"], over["allocation"]
    # The quiet count is the number worth watching here: it is how much of the
    # book has no previous close and is therefore absent from the day move
    # rather than sitting in it as a zero.
    say(f"  Overview: {over['n']} names folded from {len(holdings)} rows; "
        f"{alloc['n']} tiles laid out; day move "
        + ("unmeasurable" if day["pct"] is None else f"{day['pct']:+.2f}%")
        + f" over {day['covered_pct']:.0f}% of the book "
          f"({day['n_quiet']} quiet)")

    html_path, json_path = render.write(data)
    say(f"  Rendered: {html_path}")

    if cached:
        # Not dry_run - not called at all. The alert dedupe state notify keeps
        # is what stops the same alert being sent twice; a refresh touching it
        # 26 times a day would either spam or, worse, quietly mark tomorrow's
        # real alert as already seen.
        sent = {"sent": 0, "skipped": 0}
        say("  Telegram: not contacted - refresh re-prices, it does not alert")
    else:
        sent = notify.notify(alerts, data, dry_run=quiet)
        # 'sent' counts alerts, and they all travel in one message - say so, or
        # the line reads as if you were just messaged eight times.
        say(f"  Telegram: "
            + ("no message - nothing new" if not sent["sent"]
               else f"1 message carrying {sent['sent']} alert"
                    f"{'' if sent['sent'] == 1 else 's'}")
            + f" ({sent['skipped']} already known)"
            + (f", problem: {sent['problem']}" if sent.get("problem") else ""))

    summary = {
        "at": started.isoformat(timespec="seconds"),
        "mode": mode,
        "seconds": round((dt.datetime.now() - started).total_seconds(), 1),
        "status": state["status"],
        "value_eur": data["totals"]["value_eur"],
        "cost_eur": data["totals"]["cost_eur"],
        "pl_pct": data["totals"]["pl_pct"],
        "positions": len(holdings),
        "watchlist": len(watchlist),
        "priced": len(quotes), "symbols": len(symbols),
        "alerts": len(alerts), "notified": sent["sent"],
        "problems": [p["title"] for p in state["problems"]],
    }
    if cached:
        # A separate file, and no history line.
        #
        # Checked rather than assumed: `history.jsonl` is NOT one row per day -
        # it already holds 32 records across 6 dates, because every manual run
        # appends one. So the objection is not "it would stop being daily". It
        # is that a record carries no `mode`, so a scheduled 26-a-day cadence
        # would be indistinguishable from the 07:40 run inside the one file any
        # future chart of the book's value reads - and a day's change computed
        # across a mixed series would be wrong with nothing to show for it.
        # An intraday value series is worth having; it needs a field saying
        # what it is first. Until then the refresh stays out.
        write_refresh_beat(summary)
    else:
        write_heartbeat(summary)
        append_history({
            "date": started.date().isoformat(),
            "at": summary["at"],
            "value_eur": summary["value_eur"], "cost_eur": summary["cost_eur"],
            "pl_pct": summary["pl_pct"], "status": summary["status"],
            "by_account": _by_account(holdings),
            "holdings": {h["ticker"]: h["value_eur"] for h in data["holdings"]},
        })
    say(f"  {state['headline']}: {state['detail']}")
    return summary


def _by_account(holdings):
    out = {}
    for row in holdings:
        out[row["account"]] = round(out.get(row["account"], 0)
                                    + (row["value_eur"] or 0), 2)
    return out


# ----------------------------------------------------------------- selftest

# Directories the .gitignore excludes wholesale. Anything outside these is a
# candidate for being committed, so it is what the leak scan has to read.
_NOT_COMMITTED = {"state", "out", "__pycache__", ".pytest_cache", ".git",
                  ".venv", "venv"}

# A Nordnet account number is eight digits. Every eight-digit run that may
# appear in a committable file is listed here by hand, and this list is the
# whole point: the identifier scan below can only ever catch numbers that are
# already in portfolio.local.json, so a real account number typed from memory,
# from a checkpoint, or from a closed account sails straight through it. That
# has now happened twice, both times into tests/. Shape catches what the
# identifier set cannot.
#
# Adding an entry here is meant to be a deliberate act by a person who has
# looked at the number. If a test needs an account, use one of the fakes below
# rather than extending the list - a public commit cannot be unpublished.
_EIGHT_DIGITS = re.compile(r"(?<!\d)\d{8}(?!\d)")
_KNOWN_EIGHT = {
    "12345678", "87654321",          # portfolio.example.json, the documented fakes
    "11111111", "22222222", "99999999",   # test fixtures, visibly not real
    "00000000",                      # the all-zero UUID in the example file
    "86400000",                      # milliseconds in a day (assets/app/core.js)
}


def _account_shape_scan():
    """Eight-digit runs in committable files that nobody has vouched for.

    Deliberately dumber than the identifier scan and that is the value: it
    knows nothing about what Daniel owns, so it cannot be defeated by a number
    the private file has never seen.
    """
    found = []
    for path, rel, text in _committable_files():
        for hit in sorted(set(_EIGHT_DIGITS.findall(text))):
            if hit not in _KNOWN_EIGHT:
                line = next((i for i, ln in enumerate(text.splitlines(), 1)
                             if hit in ln), 0)
                found.append(f"{rel}:{line}: {hit}")
    if found:
        return False, (f"{len(found)} unvouched eight-digit run(s), "
                       f"first {found[0]} - if it is not an account, add it to "
                       "_KNOWN_EIGHT; if it is, remove it from the file")
    return True, f"{len(_KNOWN_EIGHT)} vouched, no others"


def _git_ignored(paths):
    """Which of these would git refuse to commit? None if git cannot say.

    The scan used to decide this itself, from a hand-kept list of directory
    names. That list was a second, worse copy of .gitignore, and it drifted the
    first time a new ignored directory appeared: `deploy/public/` holds the
    rendered book, .gitignore excludes it, and the scan read it anyway and
    reported the account numbers inside it as a leak. A guess about what is
    committable is the same bug as a status that claims more than it means -
    so ask the authority instead of modelling it.
    """
    # Forward slashes going in, forward slashes coming back. Handed a Windows
    # path, git echoes it C-quoted - `"deploy\\public\\index.html"`, with the
    # quotes and the doubled backslash - which matches no key any caller will
    # build, so every lookup silently misses and the whole scan quietly widens.
    #
    # Bytes, not text. `text=True` runs newline translation on the way IN as
    # well as out, so on Windows the "\n" separators below reach git as
    # "\r\n" and every path arrives with a trailing carriage return attached.
    # Git dutifully treats that CR as part of the filename, and the answers
    # come back keyed to names that match nothing the caller will ever look
    # up. It is the file-format version of this repo's recurring bug: the
    # reply looks like an answer and is about a slightly different question.
    wanted = [p.as_posix() for p in paths]
    try:
        proc = subprocess.run(
            ["git", "check-ignore", "--stdin"],
            cwd=str(C.ROOT), input="\n".join(wanted).encode("utf-8"),
            capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    # 0 = at least one ignored, 1 = none ignored. Anything else means git did
    # not answer the question, and a non-answer must not read as "nothing is
    # ignored" - that would be a scan that passes by failing.
    if proc.returncode not in (0, 1):
        return None
    out = proc.stdout.decode("utf-8", "replace")
    ignored = {ln.strip().strip('"') for ln in out.splitlines() if ln.strip()}
    # A result that claims nothing at all is ignored, in a repo whose
    # .gitignore is the only reason it is publishable, is not a result.
    if not ignored:
        return None
    return ignored


def _committable_files():
    """Every file a `git push` could carry, as (path, relative path, text)."""
    candidates = [p for p in sorted(C.ROOT.rglob("*")) if p.is_file()
                  and not set(p.relative_to(C.ROOT).parts) & {".git"}]
    ignored = _git_ignored([p.relative_to(C.ROOT) for p in candidates])

    for path in candidates:
        rel = path.relative_to(C.ROOT)
        if ignored is not None:
            if rel.as_posix() in ignored:
                continue
        elif set(rel.parts) & _NOT_COMMITTED:
            # Fallback only: git was not available. Coarser, and it is the
            # reason _NOT_COMMITTED still exists.
            continue
        # Belt and braces, and the load-bearing half when git cannot answer:
        # .env and the *.local.* files are gitignored, which is exactly why the
        # real numbers live in them. Reading them here would report the secret
        # as a leak from the one place it belongs.
        if path.suffix in {".csv", ".pyc"} or "local" in rel.name or rel.name == ".env":
            continue
        try:
            yield path, rel, path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue


def _leak_scan():
    """Would a `git push` of this folder disclose the book?

    The repo is publishable only because the holdings live in one gitignored
    file. That is a property of the *current* file layout, not of the code, so
    nothing stops a later edit from pasting a symbol map back into config.py -
    and the failure is silent and permanent, because a public commit cannot be
    unpublished. So it is asserted on every selftest rather than trusted.

    Looks for the two things that identify the book: ISINs (12 chars, the two
    leading letters are a country code) and broker account numbers.

    Necessary and not sufficient. It can only match what portfolio.local.json
    already names, so it is paired with _account_shape_scan, which matches on
    shape and therefore catches numbers this set has never heard of.
    """
    secrets = set(C.YAHOO) | set(C.ACCOUNTS)
    if C.EQUITY_LOG_DATA_SOURCE:
        secrets.add(C.EQUITY_LOG_DATA_SOURCE)

    found = []
    for path, rel, text in _committable_files():
        if rel.name == ".gitignore":
            continue
        hits = sorted(s for s in secrets if s in text)
        if hits:
            found.append(f"{rel}: {', '.join(hits[:3])}")

    if found:
        return False, f"{len(found)} committable file(s) leak: {found[0]}"
    return True, f"{len(secrets)} identifiers, none in committable files"


def selftest():
    """Offline wiring checks. Fails loudly, by name, on the things that rot."""
    checks, failed = [], 0

    def check(name, ok, detail=""):
        nonlocal failed
        checks.append((name, ok, detail))
        if not ok:
            failed += 1

    # This one is first because it is the failure the scheduler is most likely
    # to hit: this machine has several Pythons and only one of them has
    # yfinance. A task that picks the wrong interpreter fails every morning
    # with no prices and nothing to show for it.
    try:
        import yfinance
        check("python: yfinance importable",
              True, f"{yfinance.__version__} @ {sys.executable}")
    except Exception as exc:
        check("python: yfinance importable", False,
              f"{exc} - running {sys.executable}; use run.ps1")

    check("config: project folder exists", C.PROJECT_DIR.exists(), str(C.PROJECT_DIR))
    check("config: template present", render.TEMPLATE.exists(), str(render.TEMPLATE))
    # Every guard below reads the assembled page, never a part file: a guard
    # that passed against a part the shell had stopped including would be
    # vouching for code the page does not run.
    try:
        tmpl = render.template_source()
        check("assets: every app part assembled once, in order", True,
              f"{len(render.APP_PARTS)} parts, {len(tmpl.splitlines())} lines")
    except Exception as exc:                       # noqa: BLE001 - report, never crash
        tmpl = ""
        check("assets: every app part assembled once, in order", False, str(exc))
    check("config: template has data marker", render.MARKER in tmpl)
    check("config: template has chart-lib marker", render.LIB_MARKER in tmpl)
    # Vendored, not linked. If this file goes missing the page still opens but
    # the middle pane is blank, which is exactly the kind of quiet breakage the
    # selftest exists to make loud.
    lib = render.CHARTLIB.stat().st_size if render.CHARTLIB.exists() else 0
    check("assets: chart library vendored", lib > 100_000,
          f"{lib // 1024} KB" if lib else f"missing: {render.CHARTLIB}")
    # Without this the euro sign renders as "a-hat-euro" the moment the file is
    # opened over http rather than from disk. Caught by eye, not by the tests.
    check("config: template declares utf-8", 'charset="utf-8"' in tmpl[:1024])
    # The sheet's interactive layer has no test that can fail - a template
    # edited back into flat tables still renders, still smoke-tests clean, and
    # just quietly stops being drivable. These are the three hooks the whole
    # thing hangs off: the section nav container, the per-section marker the
    # nav and the collapse are built from, and the state object the tables
    # read. Losing any one of them is silent everywhere else.
    hooks = [h for h in ('id="sheetnav"', 'data-sec=', 'const SS =')
             if h not in tmpl]
    check("assets: sheet is still interactive", not hooks,
          f"template lost: {', '.join(hooks)}" if hooks
          else "nav, collapsible sections and shared filter state all present")
    # The page is addressable, and that is easy to lose by accident. Without a
    # route a reload always lands on the Overview, the browser's back button
    # leaves the page from wherever you were, and a drawer three sections deep
    # cannot be linked or returned to. None of that throws, logs, or shows up
    # in a render, so nothing else here would notice it going.
    route = [h for h in ('function applyHash(', 'function syncHash(',
                         "addEventListener('popstate'") if h not in tmpl]
    check("assets: the page still has a route", not route,
          f"template lost: {', '.join(route)}" if route
          else "hash is read at boot, written on change, and honours back")
    # The sheet nav's button labels are authored on the headings rather than
    # scraped out of them. They used to be `textContent.split('—')[0]`, which
    # made every nav button a side effect of a sentence: rewriting a heading
    # renamed a button, silently. The fallback is still in the template on
    # purpose, so this counts labels instead of forbidding the fallback.
    labels = tmpl.count('data-label="')
    secs = tmpl.count('<h2 data-sec="')
    check("assets: sheet nav labels are authored, not scraped",
          secs > 0 and labels >= secs,
          f"{labels} authored label(s) for {secs} section heading(s); "
          f"a section with no data-label falls back to scraping its prose"
          if labels < secs else f"{labels} labels for {secs} sections")
    # Data is a drawer, not a view. It sat inside the view nav styled as a
    # third peer tab, which taught the reader a rule the page then broke. The
    # test is structural: the trigger must live outside the nav element, and
    # must describe itself as expanding something rather than as selected.
    nav_block = tmpl.split('<nav class="vnav"')[-1].split("</nav>")[0] \
        if '<nav class="vnav"' in tmpl else ""
    drawer = []
    if 'id="t-sheet"' in nav_block:
        drawer.append("the data trigger is back inside the view nav")
    before, _, after = tmpl.partition('id="t-sheet"')
    if 'aria-expanded' not in before[-200:] and 'aria-expanded' not in after[:200]:
        drawer.append("the data trigger no longer says aria-expanded")
    check("assets: data is a drawer, not a third tab", not drawer,
          "; ".join(drawer) if drawer
          else "trigger sits outside the view nav and announces expansion")
    # Freshness is a fact about a price, so it is stated at the price. The four
    # states must stay four: `build` and `stale` render the same number from the
    # same moment and mean opposite things - nobody asked, versus asked and
    # refused - and collapsing them is this repo's own bug class wearing a
    # price. The marks must also actually reach the four places a price is
    # printed; a vocabulary nothing renders is decoration.
    # Named down to the call, not the identifier: `LIVEMISS in tmpl` survives
    # renaming every use to LIVEMISSX, which a mutation pass caught. The dot is
    # what makes the check bite.
    fr = []
    for needed in ('function freshnessOf(', 'LIVEASK.add(', 'LIVEASK.has(',
                   'LIVEMISS.add(', 'LIVEMISS.has(', 'LIVEMISS.clear('):
        if needed not in tmpl:
            fr.append(f"template lost {needed}")
    for st in ('live', 'build', 'stale', 'unpriced'):
        if f"  {st}: [" not in tmpl:
            fr.append(f"freshness state `{st}` is gone")
    marks = tmpl.count('${fresh(')
    if marks < 4:
        fr.append(f"only {marks} price(s) carry a freshness mark, expected 4")
    check("assets: every price says how old it is", not fr,
          "; ".join(fr) if fr
          else f"four states, {marks} marked prices, asked and missed tracked")
    # Same argument one level up. The Overview is the page's landing surface
    # and it is built entirely in script: delete the grid container and the
    # page still opens, still smoke-tests clean, and simply shows an empty
    # screen where the book used to be. Four hooks, same as above - the two
    # containers, the view switch, and the treemap tiles that are the one
    # thing here the browser must not be allowed to lay out for itself.
    ov = [h for h in ('id="ovgrid"', 'id="v-overview"', 'function setView',
                      'class="tmap"') if h not in tmpl]
    check("assets: overview is still built", not ov,
          f"template lost: {', '.join(ov)}" if ov
          else "grid, view switch and treemap container all present")

    # Home is the landing surface now, and it fails the same silent way: lose
    # the container or the paint call and the page opens on a blank plane with
    # every test green. Three parts, each named down to the call.
    #   - built and routed: the view, its container, and the surface switch
    #     that paints it (a tick marks it; nothing else would ever repaint it);
    #   - the curve says what it is a curve OF: the basis caption reads the
    #     payload's own coverage fields, so a curve over 51 of 57 lots cannot
    #     be read as the whole book;
    #   - Needs you counts with the one counter. The header figure reads
    #     D.alert_counts; a second count of D.alerts in this view is exactly
    #     how two surfaces came to disagree (10 flags against 11 open).
    hv = tmpl.split("function paintHome() {", 1)
    hv = hv[1].split("\nfunction ", 1)[0].split("\non(", 1)[0] if len(hv) == 2 else ""
    bs = tmpl.split("function basisHtml() {", 1)
    bs = bs[1].split("\nfunction ", 1)[0] if len(bs) == 2 else ""
    nd = tmpl.split("function needsHtml() {", 1)
    nd = nd[1].split("\nfunction ", 1)[0] if len(nd) == 2 else ""
    ps = tmpl.split("function paintSurface(s) {", 1)
    ps = ps[1].split("\nfunction ", 1)[0] if len(ps) == 2 else ""
    home = [h for h in ('id="v-home"', 'id="home"') if h not in tmpl]
    if not hv:
        home.append("paintHome() not found")
    if "paintHome()" not in ps:
        home.append("paintSurface no longer paints home")
    tk = tmpl.split("function repaint() {", 1)
    tk = tk[1].split("let inflight", 1)[0] if len(tk) == 2 else ""
    if "'home'" not in tk:
        home.append("a tick no longer marks home")
    for f in ("PERF.n_included", "PERF.n_lots", "PERF.cost_covered_pct", "PERF.excluded"):
        if f not in bs:
            home.append(f"the curve basis no longer reads {f}")
    if "basisHtml()" not in hv:
        home.append("the curve basis is no longer printed")
    if "D.alert_counts" not in nd or "D.alert_counts" not in hv:
        home.append("Needs you no longer counts from D.alert_counts")
    if ".length}" in nd or "list.length :" in nd:
        home.append("Needs you prints a count of its own")
    check("assets: home is built, says its basis and counts once", not home,
          "; ".join(home) if home
          else "view, paint and tick wired; basis from 4 payload fields; one counter")

    # Holdings and the Position detail additions fail the same silent ways as
    # Home: a view nobody routes to, a table nobody repaints on a tick, or a
    # figure that quietly turns absent into zero. Each part names its site.
    #   - built, routed and tick-marked: container, paintSurface, the repaint
    #     marks, setView's hide, applyHash's branch, boot's first paint;
    #   - the period column reads performance.py's own pct, nothing local;
    #   - absent sorts last, in both directions (holdSort);
    #   - the sparkline reads barsFor, the series the chart draws;
    #   - the risk row reads PERF.risk and says "not estimated", never 0;
    #   - the relative line is refused when the build carries no benchmark.
    def _body(sig):
        b = tmpl.split(sig, 1)
        return b[1].split("\nfunction ", 1)[0].split("\non(", 1)[0] if len(b) == 2 else ""
    hd = []
    for h in ('id="v-holdings"', 'id="holdings"', 'data-view="holdings"'):
        if h not in tmpl:
            hd.append(f"template lost {h}")
    ph = _body("function paintHoldings() {")
    if not ph:
        hd.append("paintHoldings() not found")
    if "paintHoldings()" not in ps:
        hd.append("paintSurface no longer paints holdings")
    if "'holdings'" not in tk:
        hd.append("a tick no longer marks holdings")
    if "#v-holdings" not in _body("function setView(v) {"):
        hd.append("setView no longer shows and hides #v-holdings")
    if "head === 'holdings'" not in _body("function applyHash() {"):
        hd.append("applyHash has no #/holdings route")
    bt = tmpl.split("\nthemeLabel();\npaintTape();", 1)
    if len(bt) != 2 or "paintHoldings();" not in bt[1].split("applyHash();", 1)[0]:
        hd.append("boot no longer paints holdings")
    pp_ = _body("function periodPct(p) {")
    if "PERF.attribution" not in pp_ or "a.pct" not in pp_:
        hd.append("the period column no longer reads attribution[p].pct")
    hs_ = _body("function holdSort(rows, pp) {")
    if "nx ? 1 : -1" not in hs_:
        hd.append("holdSort no longer sorts absent figures last")
    if "barsFor(r)" not in _body("function spark30(r) {"):
        hd.append("the 30-day spark no longer reads barsFor")
    rk = _body("function riskRow(sym) {")
    if "PERF.risk" not in rk or "not estimated" not in rk:
        hd.append("the risk row no longer reads PERF.risk or says 'not estimated'")
    if "riskRow(h.sym)" not in _body("function paintThesis(r) {"):
        hd.append("THE POSITION no longer prints the risk row")
    rw = _body("function relWhy(which) {")
    if "BENCH.absent" not in rw or "CURVE.n" not in rw:
        hd.append("relWhy no longer refuses a missing benchmark or curve")
    pc = _body("function paintChart(r) {")
    if "relWhy(" not in pc or "state.rel" not in pc:
        hd.append("paintChart no longer gates the relative line")
    check("assets: holdings is built, routed, and blank means absent", not hd,
          "; ".join(hd) if hd
          else "view, route, tick and boot wired; period from attribution pct; "
               "absent sorts last; risk says not estimated; relative line gated")

    # Research and Risk, the same way. Research is a board over the Equity Log
    # that must decide nothing: its marks come from D.alerts (the flags Python
    # raised), its "not held" from coverage, its Held disagreement from the
    # health problem cockpit.py raised. A board that re-tested a threshold
    # locally could disagree with Needs you about what is near a trigger.
    # Risk must read PERF.risk and print an unestimated share as absent.
    rr = []
    for h in ('id="v-research"', 'id="research"', 'data-view="research"'):
        if h not in tmpl:
            rr.append(f"template lost {h}")
    pr_ = _body("function paintResearch() {")
    if not pr_:
        rr.append("paintResearch() not found")
    if "paintResearch()" not in ps:
        rr.append("paintSurface no longer paints research")
    if "'research'" not in tk:
        rr.append("a tick no longer marks research")
    if "#v-research" not in _body("function setView(v) {"):
        rr.append("setView no longer shows and hides #v-research")
    if "head === 'research'" not in _body("function applyHash() {"):
        rr.append("applyHash has no #/research route")
    if len(bt) != 2 or "paintResearch();" not in bt[1].split("applyHash();", 1)[0]:
        rr.append("boot no longer paints research")
    if "D.alerts" not in _body("function flagsByTicker() {") or "flagsByTicker()" not in pr_:
        rr.append("research marks no longer come from D.alerts")
    if "problems" not in _body("function heldRifts() {") or "heldRifts()" not in pr_:
        rr.append("research no longer reads the Held health problems")
    if "researched_not_held" not in pr_:
        rr.append("research no longer reads coverage.researched_not_held")
    if re.search(r"trigger_gap_pct\s*[<>]", pr_ + _body("function rsCard(w, fl, rift, notHeld) {")):
        rr.append("research re-tests the trigger distance itself")
    rh = _body("function riskHtml() {")
    if "PERF.risk" not in rh or "not estimated" not in rh:
        rr.append("the risk grid no longer reads PERF.risk or says 'not estimated'")
    po = _body("function paintOverview() {")
    if "book_vol_pct" not in po or "betaPeriod()" not in po:
        rr.append("the Risk headline lost volatility or beta")
    check("assets: research and risk are built, routed, and decide nothing", not rr,
          "; ".join(rr) if rr
          else "both views routed, ticked and booted; marks from alerts, not held "
               "from coverage, rifts from health; risk reads PERF.risk, absent says so")

    # The polish pass. A tick tints what it moved, through the one repaint the
    # live module makes; the tint is the accent, never gain or loss, and stands
    # down for reduced motion. An empty fee sleeve is not a free one: the drag
    # figure goes through feeDrag on both surfaces that print it.
    pp = []
    if "paintTicked(shownSurface())" not in tk or "paintSurface(shownSurface())" in tk:
        pp.append("a live tick no longer repaints through paintTicked")
    if "tickDiff(" not in _body("function paintTicked(s) {"):
        pp.append("paintTicked no longer diffs before and after")
    css_ = tmpl.split("</style>")[0]
    kf = re.search(r"@keyframes tick\{(.*?)\n\}", css_, re.S)
    if not kf or "--accent" not in kf.group(1) or re.search(r"--(up|down|pos|neg|good|crit)", kf.group(1)):
        pp.append("the tick tint is not the accent")
    if not re.search(r"prefers-reduced-motion:\s*reduce\)\{\.tick\{animation:none", css_):
        pp.append("the tick tint ignores reduced motion")
    if "feeDrag(fees)" not in po or "feeDrag(XF)" not in _body("function paintSheet() {"):
        pp.append("a fee-drag figure no longer goes through feeDrag")
    check("assets: a tick tints what moved, and an unknown fee is not a zero", not pp,
          "; ".join(pp) if pp
          else "live repaint diffs through paintTicked; accent tint, off under reduced "
               "motion; both fee-drag figures go through feeDrag")

    # Once prices arrive in the browser, every figure derived from a price has
    # to be re-derived there too, or the page shows a live tape above a
    # build-time book and says nothing about the difference. DERIVE is the one
    # place that happens, and PARITY is the boot-time proof that its JS
    # reproduces this file's own Python rather than approximating it.
    #
    # Four hooks, and the point of each is that losing it is SILENT: the page
    # still opens, still renders, still smoke-tests clean, and simply goes on
    # displaying numbers that stopped being true an hour ago.
    der = [h for h in ('const DERIVE = (function ()', 'const PARITY = DERIVE.parity()',
                       'DERIVE.all();', 'function buildRows()') if h not in tmpl]
    check("assets: live prices still re-derive the page", not der,
          f"template lost: {', '.join(der)}" if der
          else "recompute, boot parity check, live call and row rebuild all present")

    # A tick paints the surface on screen and marks the rest; showing a
    # surface paints it first if a tick left it marked. Both halves are needed
    # and each fails silently: drop the marks and a hidden drawer opens one
    # tick behind the tape above it (measured: the stale price came back with
    # nothing logged); call paintSheet from repaint again and the page quietly
    # goes back to rebuilding thirteen hidden tables every minute.
    rp = tmpl.split("function repaint() {", 1)
    rp = rp[1].split("let inflight", 1)[0] if len(rp) == 2 else ""
    so = tmpl.split("function sheetOpen(open) {", 1)
    so = so[1].split("\nfunction ", 1)[0] if len(so) == 2 else ""
    sv = tmpl.split("function setView(v) {", 1)
    sv = sv[1].split("\nfunction ", 1)[0] if len(sv) == 2 else ""
    lazy = []
    if not rp:
        lazy.append("repaint() not found")
    else:
        # paintTicked paints through paintSurface; the tint rides on top.
        if ("paintTicked(shownSurface())" not in rp or "UNPAINTED.add(" not in rp
                or "paintSurface(s)" not in _body("function paintTicked(s) {")):
            lazy.append("repaint no longer marks then paints the shown surface")
        for direct in ("paintSheet(", "paintOverview(", "select("):
            if direct in rp:
                lazy.append(f"repaint calls {direct}) directly")
    if "UNPAINTED.has('sheet')" not in so or "flushSurface()" not in so:
        lazy.append("sheetOpen no longer paints what a tick left behind")
    if "UNPAINTED.has(v)" not in sv:
        lazy.append("setView no longer paints what a tick left behind")
    check("assets: a tick paints only what is on screen", not lazy,
          "; ".join(lazy) if lazy
          else "hidden surfaces marked on tick, painted on the way in")

    # The look-through follows a price only while three things hold together:
    # the build carries the weights, the recompute uses them, and the parity
    # walk checks them. Lose the first and the page quietly falls back to "as
    # at build" everywhere; lose the second or third and it can claim live
    # figures it never recomputed, or recompute them wrong with nothing
    # comparing. Each part below names its own call site.
    lt_in = exposure.inputs(
        {"S.X": {"fields": {"sector": "Technology", "industry": "Chips",
                            "country": "Sweden", "pe": 9.0}}},
        {"F.X": {"fields": {"sectors": {"technology": 60.0},
                            "top_holdings": [{"symbol": "S.X", "name": "S",
                                              "pct": 5.0, "extra": 1}],
                            "ter": 0.2, "valuation": {"pe": 20.0}}}})
    lt_want = {"stocks": {"S.X": {"sector": "Technology", "industry": "Chips",
                                  "country": "Sweden"}},
               "funds": {"F.X": {"sectors": {"technology": 60.0},
                                 "top_holdings": [{"symbol": "S.X", "name": "S",
                                                   "pct": 5.0}]}}}
    lt = []
    if lt_in != lt_want:
        lt.append(f"exposure.inputs returned {lt_in}")
    # Concatenated so this line cannot satisfy its own search.
    with open(__file__, encoding="utf-8") as fh:
        wired = ("lookthrough=" + "exposure.inputs(funda, comp)") in fh.read()
    if not wired:
        lt.append("the build no longer passes exposure.inputs to render.payload")
    if "lookthrough" not in render.payload([], [], [], {}, {}, {},
                                           lookthrough={"stocks": {}, "funds": {}}):
        lt.append("render.payload drops the lookthrough key")
    for name in ("sectors", "industries", "geography", "names", "overlap"):
        if f"{name}: {name}(pos, LT, expTotal)" not in tmpl:
            lt.append(f"DERIVE.all no longer restates exposure.{name}")
    if "for (const k of ['sectors', 'industries', 'geography', 'names', 'overlap'])" \
            not in tmpl:
        lt.append("parity() no longer walks the look-through")
    # One "as at build" for the look-through, inside lookMark, which drops it
    # only when all() reports it actually ran. A second bare one is a site that
    # went back to claiming staleness, or a new site that never learned.
    if tmpl.count("atBuild(LOOKTHRU_WHY)") != 1 or tmpl.count("lookMark())") < 4:
        lt.append(f"{tmpl.count('atBuild(LOOKTHRU_WHY)')} bare look-through marks, "
                  f"{tmpl.count('lookMark())')} lookMark call sites")
    # The book's time dimension, run on a two-name fixture book rather than
    # read off the last build, so a regression shows here before it shows as a
    # plausible-looking curve. The two negative controls: a price moved must
    # move the curve and the attribution; benchmark bars removed must give "no
    # benchmark", never a zero excess. Plus the wiring the build depends on.
    def _pf(bump=1.0, bench=True, last=1.0):
        day = lambda i: (dt.date(2025, 1, 1) + dt.timedelta(days=i)).isoformat()
        bars = lambda xs: {"bars": [[day(i), x, x, x, x, 0] for i, x in enumerate(xs)]}
        wave = [100 * (1 + 0.02 * math.sin(i * 0.7)) for i in range(40)]
        b = [50 * bump * (1 + 0.01 * i) for i in range(40)]
        b[-1] *= last
        return performance.build(
            [{"isin": "A", "units": 1, "cost_eur": 100, "bought": day(0), "ccy": "EUR"},
             {"isin": "B", "units": 1, "cost_eur": 50, "bought": day(5), "ccy": "EUR"}],
            {"A": "A.X", "B": "B.X"},
            {"A.X": bars(wave), "B.X": bars(b)},
            {"BENCH": bars(wave)} if bench else {}, {},
            {"symbol": "BENCH", "label": "b", "ccy": "EUR"})
    pf = []
    base, moved, blind = _pf(), _pf(bump=1.1), _pf(bench=False)
    # The per-name period return Holdings prints. Only B's last close moves, so
    # B's figure must move and A's must not - a pct lifted from somewhere else,
    # or computed off the book rather than the name, fails one side or the other.
    tilt = _pf(last=1.05)
    pct_of = lambda res, s: next((a.get("pct") for a in res["attribution"]["ALL"]
                                  if a["symbol"] == s), None)
    if pct_of(base, "B.X") is None or pct_of(base, "B.X") == pct_of(tilt, "B.X"):
        pf.append("a moved close did not move that name's attribution pct")
    if pct_of(base, "A.X") != pct_of(tilt, "A.X"):
        pf.append("moving one name's close moved another name's attribution pct")
    if base.get("basis") != "held-lots":
        pf.append(f"the curve no longer states its basis ({base.get('basis')!r})")
    if base["curve"]["value"] == moved["curve"]["value"]:
        pf.append("a moved price did not move the curve")
    if base["attribution"]["ALL"] == moved["attribution"]["ALL"]:
        pf.append("a moved price did not move the attribution")
    if base["periods"]["ALL"]["excess_pp"] is None:
        pf.append("a present benchmark produced no excess")
    if any(s and s["excess_pp"] is not None for s in blind["periods"].values()):
        pf.append("no benchmark bars still produced an excess")
    with open(__file__, encoding="utf-8") as fh:
        src = fh.read()
    if ("performance=" + "perf)") not in src:
        pf.append("the build no longer passes performance to render.payload")
    if ("C.BENCHMARK" + '["symbol"]') not in src:
        pf.append("the build no longer fetches the benchmark")
    check("performance: curve, benchmark and attribution answer to their inputs",
          not pf, "; ".join(pf) if pf
          else "basis stated, a moved price moves curve and attribution, "
               "a moved close moves only its own name's pct, "
               "no benchmark bars give no excess")

    # One count for every surface, and the page restates the tier the way
    # Python does - the parity walk in smoke compares the field.
    tr = []
    probe = [{"level": "good", "key": "decay:X:5"}, {"level": "warning", "key": "k"},
             {"level": "warning", "key": "h", "health": True}]
    if [a["tier"] for a in analyse.triage(probe)] != ["act", "watch", "tailwind"]:
        tr.append(f"triage gave {[a['tier'] for a in analyse.triage(probe)]}")
    if render.payload([], [], probe, {}, {}, {}).get("alert_counts") != \
            analyse.alert_counts(probe):
        tr.append("render.payload does not carry analyse.alert_counts")
    if ("alerts = " + "analyse.triage(alerts)") not in src:
        tr.append("the build no longer triages the alert list")
    if "D.alert_counts = alertCounts(D.alerts)" not in tmpl \
            or "push(...triage([...found, ...appended]))" not in tmpl:
        tr.append("DERIVE.alerts no longer restates the tier and the counts")
    check("alerts: triaged into act / watch / tailwind, counted once", not tr,
          "; ".join(tr) if tr else "tiers derived in Python and restated on the page")

    check("assets: the look-through follows a price", not lt,
          "; ".join(lt) if lt
          else "weights emitted, five breakdowns restated and parity-walked, "
               "marks gated on the recompute having run")

    # The bug this replaced: the live layer summed its own totals inline, a few
    # lines and one rounding step different from analyse.value_holdings, and
    # the two answers diverged silently. Any `D.totals =` outside DERIVE means
    # a second denominator has grown back.
    #
    # Counted rather than forbidden outright, because DERIVE legitimately
    # assigns it once - as a `D.totals || {}` guard before writing INTO it.
    totals_writes = tmpl.count("D.totals =")
    check("assets: only one place computes the book's total", totals_writes == 1,
          f"{totals_writes} assignments to D.totals; expected exactly 1 "
          "(DERIVE's own guard). A second one is a second denominator."
          if totals_writes != 1 else "one assignment, inside DERIVE")

    # The chart is the only element on the page that measures its own container,
    # and with autoSize on it gets exactly one chance - the vendored library
    # makes resize() a no-op for as long as the observer is installed. The
    # zero-size guard in paintChart is what keeps construction out of a hidden
    # container. Delete it and the page still opens, still smoke-tests clean,
    # and builds a zero-wide chart on every cold load; whether it ever recovers
    # is then the ResizeObserver's business rather than this repo's.
    guard = [h for h in ('const rect = box.getBoundingClientRect();',
                         'if (!rect.width || !rect.height) return;')
             if h not in tmpl]
    check("assets: chart refuses a box it cannot measure", not guard,
          f"template lost: {', '.join(guard)}" if guard
          else "paintChart still defers on a zero-size container")

    # Two narrow tiers, not one. The single stacked fallback this replaced was
    # measured at a 1000px canvas: 2589px of page, the thesis 1077px below the
    # fold, and the rail a 320px box over 2019px of names nested inside a page
    # that also scrolled. Collapsing the tiers back into one breakpoint is the
    # obvious tidy-up and it restores exactly that.
    tiers = [t for t in ('(max-width:1180px) and (min-width:761px)',
                         'grid-template-areas:"rail mid" "rail thesis"',
                         '(max-width:760px)') if t not in tmpl]
    check("assets: narrow layout keeps both tiers", not tiers,
          f"template lost: {', '.join(tiers)}" if tiers
          else "two-column tier and one-column fallback both present")

    # The Activity section is the only part of the sheet that must render when
    # it has nothing to show, because its empty state carries the finding: an
    # absent section reads as "nothing was sold", and the thing it most often
    # has to say is "I could not tell". The natural tidy-up here is the one
    # every other section gets - `!rows.length ? '' : ...` around the whole
    # block - and applying it would restore the exact defect the module was
    # written for, silently. So the hooks checked are the section itself AND
    # the sentence that distinguishes the two empty states.
    act = [h for h in ('data-sec="act"', 'No comparison was possible',
                       'it is the absence of a report')
           if h not in tmpl]
    check("assets: activity says which kind of empty it is", not act,
          f"template lost: {', '.join(act)}" if act
          else "the section and both of its empty states are present")

    # The wide tier, which is the one no test here can reach: the Chrome
    # sidebar caps innerWidth at 955 and resize_window does not move it, so
    # every browser measurement this repo has ever taken was of a narrow tier.
    # Two things hold the twelve-track grid up and both fail silently.
    #
    # The tracks: on `auto-fit` the viewport chose the column count, which at
    # 1920 resolved to six and left Concentration alone on a row with five
    # empty tracks beside it. Declared spans mean nothing without fixed tracks.
    #
    # The scoping: `.ovgrid > .ov-8` and `.ovgrid > *` TIE on specificity
    # (0,1,1 each - one class, one element), so source order decides between
    # them. Scoped, every span class is declared after the default it must beat
    # and beats it. Unscoped, a bare `.ov-8{}` is (0,1,0), loses to the `> *`
    # default outright, and the card silently takes 4 tracks instead of 8. The
    # page still opens, the smoke test still passes, every unit test stays
    # green, and the orphan-row bug is back at a width nobody here can measure.
    css = re.sub(r"/\*.*?\*/", " ", tmpl.split("</style>")[0], flags=re.S)
    grid = []
    # Read the tracks off the `.ovgrid` rule itself, not off the stylesheet.
    # `.ovtop` declares the same twelve tracks one rule below - deliberately,
    # so a stat edge lines up with a card edge - so a substring search over the
    # whole sheet stays satisfied by the headline band long after the card grid
    # has gone back to auto-fit. That version of this check was written first
    # and the mutation run is the only reason it did not ship.
    ovgrid = re.search(r"\.ovgrid\{([^}]*)\}", css)
    if not ovgrid:
        grid.append("the .ovgrid rule is gone")
    elif "grid-template-columns:repeat(12,minmax(0,1fr))" not in ovgrid.group(1):
        grid.append("the twelve fixed tracks are gone (auto-fit again?): "
                    + ovgrid.group(1).strip()[:70])
    spans = re.findall(r"([^{}]*\.ov-\d+[^{}]*)\{", css)
    loose = sorted({part.strip() for sel in spans for part in sel.split(",")
                    if ".ov-" in part
                    and not part.strip().startswith(".ovgrid > .ov-")})
    if loose:
        grid.append(f"span rules not scoped as children: {', '.join(loose)}")
    check("assets: overview spans outrank the grid default", not grid,
          "; ".join(grid) if grid
          else f"twelve fixed tracks, {len(spans)} span rules all scoped "
               f"`.ovgrid > .ov-N`")

    # The type scale is only a scale while it is the only source of sizes. It
    # decayed into 15 font-sizes, 10 weights and 10 radii once before, one rule
    # at a time, and no single edit in that drift looked wrong on its own. So
    # the check is not "is there a scale" - it is "is anything still bypassing
    # it". Raw literals are counted outside the :root block that defines them.
    style = tmpl.split("</style>")[0]
    body_css = style[style.index("*{box-sizing:border-box}"):] \
        if "*{box-sizing:border-box}" in style else style
    raw = {name: sorted(set(re.findall(pat, body_css)))
           for name, pat in (("font-size", r"font-size:([\d.]+px)"),
                             ("font-weight", r"font-weight:(\d+)"),
                             ("border-radius", r"border-radius:([\d.]+px)"),
                             ("gap", r"gap:([\d.]+px)"))}
    # Line height was the one axis with no token at all: eight values between
    # 1.05 and 1.5, so two cards showing the same kind of thing disagreed by
    # accident. `1` is exempt and stays exempt - on the freshness mark and the
    # chip's button it is an icon metric, the deliberate "this box is exactly
    # as tall as its glyph", not a rhythm decision.
    raw["line-height"] = sorted({v for v in re.findall(r"line-height:([\d.]+)\b",
                                                       body_css) if v != "1"})
    stray = {k: v for k, v in raw.items() if v}
    check("assets: type scale has no bypasses", not stray,
          "; ".join(f"{k}: {', '.join(v)}" for k, v in stray.items()) if stray
          else "sizes, weights, radii, gaps and line heights all come from "
               ":root tokens")

    # One bordered box, three names. .card and .stat were byte-identical and
    # .xcard was a near-copy, which is the state in which a fourth gets written
    # - nobody diffs a rule they are about to add. The test is that the shared
    # rule exists AND that none of the three has quietly re-grown its own.
    #
    # Second half: spacing set as an inline style inside a JS template string is
    # invisible to the stylesheet and cannot be overridden by anything. Twenty
    # of them had accumulated, spelling one idea - the gap between a block and
    # the note explaining it - as 8px, 9px, 10px and 11px. The count is what is
    # checked, because there are legitimate inline styles here (a treemap
    # rectangle's position is data, not design) and forbidding the mechanism
    # would forbid those too.
    box = []
    if ".card,.stat,.xcard{" not in tmpl.replace(" ", "").replace("\n", ""):
        box.append("the shared box rule is gone")
    flat = re.sub(r"\s+", "", body_css)
    # Anchored, because the shared rule's own selector list ENDS in `.xcard{`
    # and a plain substring test flags it as the thing it is preventing. The
    # lookbehind is what makes this a test of a standalone rule.
    for name in (".card", ".stat", ".xcard"):
        if re.search(r"(?<![,\w.-])" + re.escape(name) + r"\{", flat):
            box.append(f"{name} has its own surface rule again")
    inline_margin = len(re.findall(r'style="[^"]*margin[^"]*:\s*\d', tmpl))
    if inline_margin > 2:
        box.append(f"{inline_margin} inline margin styles, expected at most 2")
    check("assets: one box rule, not three", not box,
          "; ".join(box) if box
          else f"card, stat and xcard share one surface; {inline_margin} "
               f"inline margin style(s) left")

    # `overlap()` was computed on every run for months, logged to the console,
    # written into the payload - and never rendered. Nothing failed, because
    # nothing was watching the seam between what the analysis produces and what
    # the page consumes. That is the expensive kind of dead code: it costs a
    # Yahoo call and a paragraph of reasoning per run and returns a number
    # nobody can see.
    #
    # So the guard is written against the seam rather than against this one
    # section. It reads the keys `look_through()` actually returns and asks the
    # template for each. Adding a key to the payload and forgetting to surface
    # it now fails here by construction, which is the only version of this check
    # worth having - a hardcoded list of section names would have passed
    # happily for the whole time overlap was missing.
    lt = re.search(r"def look_through\(.*?\n    return \{(.*?)\n    \}",
                   (C.ROOT / "exposure.py").read_text(encoding="utf-8"), re.S)
    seam = []
    keys = re.findall(r'"([a-z_]+)":', lt.group(1)) if lt else []
    if len(keys) < 5:
        seam.append("could not read look_through()'s payload keys")
    for key in keys:
        if not re.search(r"\bX\." + key + r"\b", tmpl):
            seam.append(f"exposure computes `{key}` and the page never reads it")
    check("assets: nothing is computed and then dropped", not seam,
          "; ".join(seam) if seam
          else f"all {len(keys)} exposure keys reach the page")

    # The chart was the last surface the live layer did not reach. Yahoo's daily
    # series already carries today as a partial bar, so nothing looked broken -
    # the final candle was a real bar, correctly drawn, that stopped moving at
    # 07:40 while every number beside it ticked. A frozen candle under a live
    # price is this repo's signature defect wearing its most convincing
    # disguise, because there is no blank space to notice.
    #
    # Four things have to hold, and they are checked separately because they
    # fail separately:
    #   1. the live layer still feeds the bar, from BOTH call sites
    #   2. paintChart goes through the merge instead of reading the cache
    #      directly - a single reverted line there restores the frozen candle
    #      with no other symptom
    #   3. the merge is gated on the row's own freshness, so the candle and the
    #      mark beside the price cannot disagree
    #   4. the cached series is never written to
    lbar = []
    for needed in ("function noteLiveBar(", "function barsFor(", "LIVEBAR.set(",
                   "LIVEBAR.get(", "LIVEBAR.delete("):
        if needed not in tmpl:
            lbar.append(f"template lost {needed}")
    calls = tmpl.count("noteLiveBar(")
    if calls < 3:  # the definition plus a holdings and a watchlist call site
        lbar.append(f"noteLiveBar is referenced {calls}x, expected 3")
    body = tmpl.split("function paintChart(r) {", 1)[-1].split("\nfunction ", 1)[0]
    if "barsFor(r)" not in body:
        lbar.append("paintChart no longer merges the live bar")
    if "D.history" in body:
        lbar.append("paintChart reads D.history directly, bypassing the merge")
    gate = tmpl.split("function barsFor(", 1)[-1].split("\nfunction ", 1)[0]
    if "freshness === 'live'" not in gate:
        lbar.append("the live bar is no longer gated on the row's freshness")
    # Written as a live figure landing in the recorded one, which is the rule
    # this would break (CLAUDE.md 3), not as a general ban on the substring.
    for wrote in (".bars =", ".bars.push(", ".bars.splice(", ".bars[", "bars.pop("):
        if wrote in tmpl:
            lbar.append(f"something writes into the cached series: {wrote}")
    check("assets: the last candle tracks the price", not lbar,
          "; ".join(lbar) if lbar
          else f"merged in paintChart, fed from {calls - 1} call site(s), "
               f"gated on freshness, cached bars read-only")

    # The merge needs a session aggregate for the one case the daily series
    # cannot cover - a session it has not started yet. The endpoint already
    # fetches the five-minute series to read its last point, so this is data it
    # was discarding, not a new call.
    qsrc = (C.ROOT / "deploy" / "api" / "quotes.ts").read_text(encoding="utf-8")
    sess = []
    for needed in ("type Session = {", "session: Session | null", "session,"):
        if needed not in qsrc:
            sess.append(f"quotes endpoint lost `{needed}`")
    # A null in Yahoo's five-minute series means nothing traded in that bucket.
    # Zero-filling it would put a wick on the floor of the chart - the silent
    # zero, in its most visible possible form.
    if "v > 0" not in qsrc.split("const closes =", 1)[-1].split(";", 1)[0]:
        sess.append("the five-minute series no longer drops non-positive closes")
    check("assets: the quote carries its own session", not sess,
          "; ".join(sess) if sess else "open, high, low and a point count, "
                                       "nulls dropped not zero-filled")

    # 1D and 5D draw Yahoo's own intraday bars, so the chart moves with the
    # price instead of nudging one daily candle in 250. Same two contracts as
    # the quotes endpoint: a bucket with a null or zero in it is dropped, never
    # zero-filled, and the symbol travels in a POST body, not a logged URL.
    bpath = C.ROOT / "deploy" / "api" / "bars.ts"
    intra = []
    if not bpath.exists():
        intra.append("deploy/api/bars.ts is gone")
    else:
        bsrc = bpath.read_text(encoding="utf-8")
        if "v > 0" not in bsrc.split("function pos(", 1)[-1].split("}", 1)[0]:
            intra.append("the bars endpoint no longer drops non-positive values")
        if "request.method !== 'POST'" not in bsrc:
            intra.append("the bars endpoint accepts something other than POST")
    if "fetch('/api/bars'" not in tmpl:
        intra.append("the page never asks for intraday bars")
    if "state.ma[p] && !ibars" not in tmpl:
        intra.append("daily moving averages are drawn over intraday bars")
    if 'data-d="1"' not in tmpl or 'data-d="5"' not in tmpl:
        intra.append("the 1D/5D range buttons are gone")
    check("assets: 1D and 5D draw intraday candles", not intra,
          "; ".join(intra) if intra else "real 5m/15m bars, refetched each poll, "
                                         "nulls dropped, POST only, MAs off")

    # Right-aligned is correct for the numeric columns and wrong for every word
    # column, which is how six tables came to right-rag their sector, account
    # and currency cells against a hard edge. The opt-out has to exist AND be
    # used; a rule nobody applies is the same as no rule.
    # The count is reported rather than compared to a threshold. There is no
    # defensible number of text columns to demand - it changes whenever a
    # column is added - but a run that prints 2 where the last one printed 20
    # is a regression anybody can see, and inventing a floor here would just be
    # a recalled number pretending to be a requirement.
    marked = tmpl.count('class="t"') + tmpl.count(' t"')
    align = []
    if "th.t,td.t{text-align:left}" not in tmpl.replace(" ", ""):
        align.append("the .t opt-out rule is gone")
    elif not marked:
        align.append("the .t rule exists but nothing uses it")
    if "thead th{position:sticky" not in tmpl:
        align.append("table headers no longer stick")
    check("assets: tables align words left and numbers right", not align,
          "; ".join(align) if align
          else f"{marked} text columns opt out of the numeric default, "
               f"headers sticky")

    # An unclosed row tag is the worst kind of defect this page can have,
    # because it does not break the page - it silently shifts one table's
    # values a column left of their own headings and keeps looking tidy. The
    # funds table shipped like that: `<tr class=... data-on="0"` with no `>`,
    # so the browser parsed `<td` as an attribute, ate the symbol cell, and
    # rendered eight cells under nine headers. Every figure in that table was
    # sitting under the wrong name.
    unclosed = re.findall(r"<(tr|thead|tbody)\b[^>]{0,400}?<t[dh]\b", tmpl)
    check("assets: no table row swallows its first cell", not unclosed,
          f"{len(unclosed)} unclosed row/section tag(s): {set(unclosed)}"
          if unclosed else "every row tag closes before its cells")

    # DESIGN.md 5b says not to hand-tune the plotted colours and to re-run the
    # validator if you change one. That was unenforceable while the validator
    # lived outside the repo, so a palette could drift and nothing would notice.
    # tools/palette_check.py reads the tokens straight out of the template, so
    # this check has no second copy of the palette to go stale against.
    try:
        sys.path.insert(0, str(C.ROOT / "tools"))
        import palette_check

        # Fed the template text this function already read, so the check runs
        # against the same bytes as every other assets: check above it.
        res = palette_check.evaluate(palette_check.read_tokens(tmpl))
        check("assets: palette still separable",
              not res.failures,
              "; ".join(res.failures[:3]) if res.failures
              else f"{len(res.rows)} checks across both modes, all pass")
    # SystemExit too: read_tokens exits on a missing block, because it is also a
    # command-line tool, and uncaught that ended the whole selftest mid-run.
    except (Exception, SystemExit) as exc:         # noqa: BLE001 - report, never crash
        check("assets: palette still separable", False, f"checker failed: {exc}")

    # A placeholder target that renders as a bare number IS a policy to whoever
    # reads the page next, and the repo already has form for exactly this - a
    # derived status claiming more than it means. Both render sites have to
    # carry the marker, so both are hooked; losing either one is invisible in
    # every other check, because the page still draws a perfectly good number.
    basis = [h for h in ('title="Placeholder, not a policy"',
                         'title="Filled in by a rule, not a decision.')
             if h not in tmpl]
    check("assets: a placeholder target says so", not basis,
          f"template lost: {', '.join(basis)}" if basis
          else "marked in the coverage table and in the thesis pane")

    placeholders = sorted(i for i, b in C.TARGET_BASIS.items()
                          if b == "placeholder" and C.TARGET_WEIGHT.get(i)
                          is not None)
    check("config: placeholder targets are declared, not silent",
          all(C.TARGET_BASIS.get(i) in ("policy", "placeholder")
              for i in C.TARGET_BASIS),
          f"{len(placeholders)} placeholder, "
          f"{sum(1 for i, b in C.TARGET_BASIS.items() if b == 'policy' and C.TARGET_WEIGHT.get(i) is not None)} written policy")

    check("privacy: holdings file is gitignored", *_leak_scan())
    check("privacy: no unvouched account numbers", *_account_shape_scan())

    lots, problems = sources.nordnet_lots()
    check("nordnet: export parses", bool(lots) and not problems,
          "; ".join(problems) or f"{len(lots)} lots")
    positions = sources.positions(lots)
    unmapped = [p for p in positions if p["yahoo"] == "MISSING"]
    check("nordnet: every ISIN is mapped", not unmapped,
          ", ".join(f"{p['tunnus']} ({p['isin']})" for p in unmapped)
          or f"{len(positions)} positions")
    unbucketed = [p for p in positions if p["bucket"] == "Unclassified"]
    check("config: every ISIN has a bucket", not unbucketed,
          ", ".join(p["tunnus"] for p in unbucketed))

    # The rendered file is deployed. Build a payload from the REAL book - so the
    # search below looks for numbers that actually exist - and fail if any
    # account number reaches it, as a key or as a value (an unlabelled account
    # falls back to its number as the `account` label). Nothing is written.
    acct_nos = {p["account_no"] for p in positions if p.get("account_no")}
    try:
        blob = json.dumps(render.payload(
            [dict(p, value_eur=p["nordnet_mv_eur"]) for p in positions],
            [], [], {}, {}, {},
            activity={"changes": [dict(p) for p in positions[:1]]}),
            default=str)
        seen = sorted(n for n in acct_nos if n in blob)
        keyed = '"account_no"' in blob
        check("privacy: no account number reaches the page",
              bool(acct_nos) and not seen and not keyed,
              "no real account numbers to search for" if not acct_nos
              else f"payload carries {len(seen)} account number(s)"
              + (" and the account_no key" if keyed else "") if seen or keyed
              else f"{len(acct_nos)} searched for, none present")
    except Exception as exc:
        check("privacy: no account number reaches the page", False,
              f"payload failed to build: {exc}")

    # Yahoo 404s a fund on the earnings endpoint, so a fund that slipped into
    # this cache means the caller's class filter has broken and every run is
    # buying guaranteed failures. Reads the cache rather than the network:
    # selftest is offline.
    if C.EARNINGS_CACHE.exists():
        try:
            cached = json.loads(C.EARNINGS_CACHE.read_text(encoding="utf-8"))
        except ValueError:
            cached = {}
        funds = {C.YAHOO[i] for i, k in C.ASSET_CLASS.items()
                 if k == "fund" and C.YAHOO.get(i)}
        n, leaked = earnings_cache_leaks(cached, funds)
        check("earnings: funds are not asked", not leaked,
              f"in the cache: {', '.join(leaked)}" if leaked
              else f"{n} stocks cached, no funds")

    # The page's own script, executed. Every check above reads the template as
    # text; this one runs it, under tests/smoke.mjs, against the last real
    # book re-rendered through the CURRENT template - so a template edit is
    # tested before the next refresh, not after it. Smoke also carries the
    # DERIVE parity check and the look-through's negative control, and twice
    # rotted unseen while nothing ran it. Offline: it reuses the payload the
    # last run embedded in out/dashboard.html, and renders into a temp dir.
    check("page: the script runs clean on the last real book", *page_smoke())

    level, kind = analyse.parse_trigger("Price below USD 285 does the same")
    check("analyse: trigger parser", (level, kind) == (285.0, "below"),
          f"got {level} {kind}")
    level, _ = analyse.parse_trigger("below 3,700p")
    check("analyse: thousands separator", level == 3700.0, f"got {level}")
    level, _ = analyse.parse_trigger("margin below 20% would worry me")
    check("analyse: ignores percentages", level is None, f"got {level}")

    check("nordnet: Finnish decimals", sources._num("1 211,5") == 1211.5)

    rows, meta = sources.equity_log()
    check("notion: Equity Log readable", bool(rows),
          f"{len(rows)} rows via {meta['mode']}"
          + (f" - {meta['problem']}" if meta.get("problem") else ""))
    if rows:
        blank = [p for p in C.NOTION_PROPS
                 if p not in C.NOTION_PROPS_OPTIONAL
                 and all(r.get(p) in (None, "") for r in rows)]
        check("notion: no property returns empty for every row", not blank,
              f"empty: {blank}" if blank else "")

    ok, problem = sources.notion_schema_ok()
    if ok is not None:
        check("notion: live schema matches config", ok, problem or "")

    width = max(len(n) for n, _, _ in checks)
    for name, ok, detail in checks:
        print(f"  {'PASS' if ok else 'FAIL'}  {name.ljust(width)}  {detail}")
    print(f"\n  {len(checks) - failed}/{len(checks)} passed")
    return failed


def page_smoke():
    """(ok, detail) from tests/smoke.mjs on the last payload, current template.

    A payload built by older Python can disagree with a newer port; the fix
    for that is a `refresh`, and the detail says so rather than hiding it.
    """
    import shutil
    import tempfile
    from pathlib import Path
    page = C.OUT / "dashboard.html"
    if not page.exists():
        return False, "no out/dashboard.html to take a payload from - run refresh once"
    node = shutil.which("node")
    if not node:
        return False, "node is not on PATH"
    html = page.read_text(encoding="utf-8")
    m = re.search(r"const D = (\{.*?\});\n", html, re.S)
    if not m:
        return False, "out/dashboard.html carries no payload"
    try:
        data = json.loads(m.group(1).replace("<\\/", "</"))
    except ValueError as exc:
        return False, f"payload in out/dashboard.html does not parse: {exc}"
    smoke = Path(__file__).resolve().parent / "tests" / "smoke.mjs"
    with tempfile.TemporaryDirectory() as tmp:
        try:
            html_path, _ = render.write(data, Path(tmp))
        except RuntimeError as exc:
            return False, f"the template does not render: {exc}"
        p = subprocess.run([node, str(smoke), str(html_path)],
                           capture_output=True, text=True, encoding="utf-8")
    out = (p.stdout + p.stderr).strip().splitlines()
    if p.returncode != 0:
        detail = " | ".join(line.strip() for line in out[:4])
        return False, (detail.replace(str(html_path), "page")
                       + " (payload from " + str(data.get("generated"))
                       + "; if the Python changed since, refresh first)")
    return True, out[-1].split("· ", 1)[-1] if out else "ran"


# ------------------------------------------------------------------- doctor

def doctor():
    beat = read_heartbeat()
    if not beat:
        print("  Never run. Try: python cockpit.py run")
        return 1
    age = (dt.datetime.now() - dt.datetime.fromisoformat(beat["at"]))
    print(f"  Last run   {beat['at']}  ({age.days}d {age.seconds // 3600}h ago)")
    # Printed on its own line, never folded into the one above. The two answer
    # different questions - "when was the board last read" and "how old is the
    # price on screen" - and a single freshness number would answer neither.
    warm = read_refresh_beat()
    if warm:
        try:
            gap = dt.datetime.now() - dt.datetime.fromisoformat(warm["at"])
            # Total minutes, not `.seconds` - that field resets every midnight
            # and would report a two-day-old refresh as twenty minutes old.
            mins = int(gap.total_seconds() // 60)
            print(f"  Refreshed  {warm['at']}  "
                  f"({mins // 60}h {mins % 60}m ago, prices only)")
        except (ValueError, KeyError, TypeError):
            pass
    print(f"  Status     {beat['status']}")
    print(f"  Book       EUR {beat['value_eur']:,.0f}  "
          f"({beat['pl_pct']:+.2f}% vs cost)")
    print(f"  Coverage   {beat['priced']}/{beat['symbols']} symbols priced, "
          f"{beat['positions']} positions, {beat['watchlist']} watchlist rows")
    print(f"  Alerts     {beat['alerts']} open, {beat['notified']} sent last run")
    if beat["problems"]:
        print("  Problems:")
        for problem in beat["problems"]:
            print(f"    - {problem}")
    else:
        print("  Problems   none")
    if HISTORY.exists():
        lines = HISTORY.read_text(encoding="utf-8").strip().splitlines()
        print(f"  History    {len(lines)} runs recorded in {HISTORY.name}")
    return 0 if beat["status"] == "ok" else 1


# -------------------------------------------------------------- sync-notion

def sync_notion(path):
    """Load an Equity Log snapshot into the cache.

    The hands-off path is a NOTION_TOKEN in .env. This exists for when there
    isn't one: Claude reads the board over MCP, writes the rows to a JSON
    file, and this imports it. Same cache either way.
    """
    raw = json.loads(open(path, encoding="utf-8").read())
    rows = raw["rows"] if isinstance(raw, dict) and "rows" in raw else raw
    if not isinstance(rows, list) or not rows:
        print("  Expected a list of row objects, or {'rows': [...]}.")
        return 1
    unknown = sorted({k for r in rows for k in r} - set(C.NOTION_PROPS) - {"page_id"})
    missing = [p for p in C.NOTION_PROPS if all(p not in r for r in rows)]
    C.STATE.mkdir(parents=True, exist_ok=True)
    C.EQUITY_LOG_CACHE.write_text(json.dumps(
        {"fetched": dt.datetime.now().isoformat(timespec="seconds"), "rows": rows},
        indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"  Cached {len(rows)} rows -> {C.EQUITY_LOG_CACHE}")
    if missing:
        print(f"  Note: no row carried {missing} - those columns will read blank.")
    if unknown:
        print(f"  Note: ignoring extra keys {unknown}.")
    return 0


# ---------------------------------------------------------------------- CLI

def main(argv=None):
    parser = argparse.ArgumentParser(prog="cockpit", description=__doc__)
    sub = parser.add_subparsers(dest="cmd")
    run_cmd = sub.add_parser("run")
    run_cmd.add_argument("--quiet", action="store_true",
                         help="analyse and render, but send nothing")
    sub.add_parser("refresh")
    sub.add_parser("selftest")
    sub.add_parser("doctor")
    sync = sub.add_parser("sync-notion")
    sync.add_argument("file")
    args = parser.parse_args(argv)

    if args.cmd == "run":
        print("Equity cockpit")
        summary = run(quiet=args.quiet)
        return 0 if summary["status"] != "broken" else 1
    if args.cmd == "refresh":
        print("Equity cockpit - intraday refresh")
        summary = refresh()
        return 0 if summary["status"] != "broken" else 1
    if args.cmd == "selftest":
        print("Selftest")
        return 1 if selftest() else 0
    if args.cmd == "doctor":
        print("Doctor")
        return doctor()
    if args.cmd == "sync-notion":
        return sync_notion(args.file)
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
