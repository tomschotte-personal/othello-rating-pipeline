"""Reconcile FTD finished events against converted .ELO files.

The live sweep can miss events entirely: GitHub throttles the cron (2026-09-27
it ran 6x instead of ~96x, and the citta di Roma events started and finished
between two runs), and events below the live-window player threshold (Perth
Invitational, 2 players) never arm a window at all. This script closes those
holes after the fact:

  1. Build the set of already-converted FTD ids by scanning wof_results for
     the 'See: https://flipthedisc.com/live/<id>' line ftd_to_elo writes.
  2. Probe ids from (highest known - LOOKBACK) to (highest known + LOOKAHEAD).
     Probe results are cached in .ftd_seen.json so each id is fetched once;
     an id is re-probed only while its event is not yet finished.
  3. Convert every event that is finished, has >= 2 players and >= 1 game,
     and is not skip-listed (XOT -> XOT rating; handicap/friendly/blitz -> never
     rated). Skipped names are printed for review.

Prints 'CONVERTED <n>' on success so the workflow knows to commit.
"""
import io
import json
import os
import re
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
sys.path.insert(0, BASE)
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')

SEEN_PATH = os.path.join(ROOT, '.ftd_seen.json')
LOOKBACK = 15
LOOKAHEAD = 10
# Never auto-rate these; they are either rated elsewhere (XOT) or not rateable.
# 'Family friendly' events (Oostende, December) ARE rated - only plain friendlies are not.
SKIP_NAME = re.compile(r'xot|handicap|(?<!family )friendly|blitz', re.IGNORECASE)


def is_xot(tid, cached):
    """FTD's own XOT flag. Names don't always say so: 'Gambrinus Open' (679) is
    XOT and slipped into wof_results via the name rule alone (2026-11)."""
    if cached.get('xot'):
        return True
    p = os.path.join(ROOT, f'tournament_{tid}.json')
    if os.path.exists(p):
        try:
            with open(p, encoding='utf-8') as f:
                return bool((json.load(f).get('info') or {}).get('xot'))
        except (OSError, ValueError):
            pass
    return False


def converted_map():
    """tid -> .ELO path for every FTD-converted result file."""
    out = {}
    results = os.path.join(ROOT, 'wof_results')
    for dirpath, _dirs, files in os.walk(results):
        for f in files:
            if not f.upper().endswith('.ELO'):
                continue
            path = os.path.join(dirpath, f)
            try:
                # Whole header up to the first round: the 'See: .../live/<id>'
                # line follows the roster, so a fixed 2000-char read missed it
                # for big events (Baganuur, 68 players, re-converted every run).
                head = []
                with open(path, encoding='utf-8', errors='replace') as fh:
                    for line in fh:
                        if line.startswith('%Round'):
                            break
                        head.append(line)
                head = ''.join(head)
            except OSError:
                continue
            m = re.search(r'flipthedisc\.com/live/(\d+)', head)
            if m:
                out[int(m.group(1))] = path
    return out


def elo_game_count(path):
    n = 0
    for line in open(path, encoding='utf-8', errors='replace'):
        if re.match(r'\s*\d+\s+\(\d+\)[<>=]\(\d+\)', line):
            n += 1
    return n


def cache_result_count(tid):
    """Decided games in the fetch cache (rounds deduped, byes excluded)."""
    try:
        with open(os.path.join(ROOT, f'tournament_{tid}.json'),
                  encoding='utf-8') as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    seen, n = set(), 0
    for r in d.get('rounds') or []:
        cur = r.get('currentRound')
        if cur in seen:
            continue
        seen.add(cur)
        for pr in r.get('pairing') or []:
            if (isinstance(pr, list) and pr and isinstance(pr[0], dict)
                    and pr[0].get('result') is not None
                    and len(pr) > 1 and isinstance(pr[1], dict)
                    and pr[1].get('id')):
                n += 1
    # The standings list every finished game per player (each game twice):
    # a cache whose rounds lack early rounds still reveals the true count.
    ns = sum(1 for st in d.get('standings') or [] if isinstance(st, dict)
             for rr in st.get('round_results') or []
             if rr.get('opponentId') and rr.get('result') in (0, 1, 2)) // 2
    return max(n, ns)


def load_seen():
    try:
        with open(SEEN_PATH, encoding='utf-8') as f:
            return {int(k): v for k, v in json.load(f).items()}
    except (OSError, ValueError):
        return {}


def save_seen(seen):
    with open(SEEN_PATH, 'w', encoding='utf-8') as f:
        json.dump({str(k): v for k, v in sorted(seen.items())}, f, indent=1)


def probe(tid):
    from shift1800_live import fetch_tournament_full
    try:
        d = fetch_tournament_full(tid)
    except Exception as e:
        return {'status': 'error', 'error': str(e)[:80]}
    info = d.get('info') or {}
    # FTD answers an unknown/deleted id with another event (2026-11-22: 697 and
    # 815+ returned the 48th WOC, id 571) - that must not be stored or converted.
    if not info.get('id') or info.get('id') != tid:
        return {'status': 'missing'}
    # Persist the cache convert() loads (fetch alone does not write it) -
    # MERGED: probing an open multi-day event must not wipe its rounds.
    from shift1800_live import save_merged_cache
    d = save_merged_cache(tid, d)
    rounds = info.get('rounds') or 0
    cur = info.get('current_round') or 0
    finished = bool(info.get('end_date')) and cur >= rounds > 0
    return {
        'status': 'finished' if finished else 'open',
        'name': info.get('name') or '',
        'end_date': info.get('end_date') or '',
        'players': len(d.get('players_list') or d.get('standings') or []),
        'xot': 1 if info.get('xot') else 0,
    }


def main():
    done_map = converted_map()
    done = set(done_map)
    seen = load_seen()
    # The window anchors on REAL events only: probed-but-missing ids must not
    # push it forward, or unfinished business falls out of the lookback
    # (2026-09-28: 654/659 were skipped exactly this way).
    real = done | {t for t, v in seen.items()
                   if v.get('status') in ('open', 'finished')}
    hi = max(real, default=590)
    pending = {t for t, v in seen.items()
               if v.get('status') in ('open', 'error', 'finished')}
    candidates = sorted(set(range(max(hi - LOOKBACK, 400),
                                  hi + LOOKAHEAD + 1)) | pending)

    n_converted = 0
    for tid in candidates:
        if tid in done:
            continue
        cached = seen.get(tid)
        # 'missing' is settled only if a HIGHER id already existed when it was
        # probed (FTD ids are sequential): an id probed before its event was
        # created must be retried (2026-11-02: 670-684 all stuck as 'missing').
        if cached and cached.get('status') == 'missing' and cached.get('hi', 0) > tid:
            continue
        if not cached or cached.get('status') != 'finished':
            fresh = probe(tid)
            # A transient fetch failure must not clobber real knowledge
            # (a probe flake once turned 'open' Torneo Pavia into 'missing').
            if (fresh.get('status') in ('missing', 'error')
                    and cached and cached.get('status') in ('open', 'finished')):
                print(f'  {tid}: probe failed, keeping status '
                      f'{cached.get("status")}: {cached.get("name", "")}')
                continue
            if fresh.get('status') == 'missing':
                fresh['hi'] = hi
            cached = fresh
            seen[tid] = cached
        if cached.get('status') != 'finished':
            print(f'  {tid}: {cached.get("status")} {cached.get("name", "")}')
            continue
        name = cached.get('name', '')
        if SKIP_NAME.search(name):
            print(f'  {tid}: SKIP (name rule): {name}')
            continue
        if is_xot(tid, cached):
            print(f'  {tid}: SKIP (FTD xot flag -> XOT rating): {name}')
            continue
        if (cached.get('players') or 0) < 2:
            print(f'  {tid}: SKIP (<2 players): {name}')
            continue
        # convert() loads the fetch cache; re-probe if it is not on disk
        # (e.g. status came from a previous run). A failed re-probe keeps the
        # 'finished' status so the next run tries again.
        if not os.path.exists(os.path.join(ROOT, f'tournament_{tid}.json')):
            fresh = probe(tid)
            if fresh.get('status') != 'finished':
                print(f'  {tid}: re-probe failed ({fresh.get("status")}), '
                      f'will retry: {name}')
                continue
            cached = fresh
            seen[tid] = cached
        print(f'  {tid}: converting finished event: {name}')
        from ftd_to_elo import convert
        try:
            out = convert(tid, synthetic_ids=True)
            print(f'    -> {out}')
            n_converted += 1
        except Exception as e:
            print(f'    FAILED: {e}')

    # Completeness check on already-converted events in the window: a
    # wrap-up fetch can capture only part of the rounds (2026-10-04: the HK
    # Championship converted 15 of 39 games and Kelvin Yang vanished; five
    # older events had the same hole). If the cache holds more decided games
    # than the .ELO file, refetch (merge) and reconvert.
    for tid in sorted(done & set(candidates)):
        nc = cache_result_count(tid)
        if nc is None:
            continue
        ne = elo_game_count(done_map[tid])
        if nc <= ne:
            continue
        print(f'  {tid}: INCOMPLETE conversion ({ne} games in .ELO, '
              f'{nc} decided in cache) - refetching...')
        try:
            from shift1800_live import fetch_or_load_tournament
            fetch_or_load_tournament(tid, force_refresh=True)
            from ftd_to_elo import convert
            out = convert(tid, synthetic_ids=True)
            print(f'    -> reconverted: {out}')
            n_converted += 1
        except Exception as e:
            print(f'    FAILED: {e}')

    save_seen(seen)
    print(f'CONVERTED {n_converted}')


if __name__ == '__main__':
    main()
