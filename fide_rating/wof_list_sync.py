"""Check our .ELO archive against the tournaments in the newest WOF rating list.

For every WOF tournament page in an id range (default: the ids after the last
run, kept in wof_sync_state.json), find our file and compare the games by WOF
player id and disc score:
  - FTD events are matched by their 'See: https://flipthedisc.com/live/<id>' line,
  - other events by date (yyyymmdd prefix) plus the WOF tournament name, then by
    date and the closest game count.
A WOF tournament without a file of ours is reported as MISSING (convert it with
wof_page_to_elo.py <tid> <file>, or from FTD when it has an FTD link).

Usage:
  python wof_list_sync.py                 # ids after the last run up to the newest
  python wof_list_sync.py --from 7860 --to 7925 [--verbose] [--no-save]
Writes wof_sync_report.md next to this script.
"""
import argparse
import glob
import html
import json
import os
import re
import sys
import time
import urllib.request
from collections import Counter

BASE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(BASE)
CACHE = os.path.join(BASE, '_wof_tournaments')
STATE = os.path.join(BASE, 'wof_sync_state.json')
REPORT = os.path.join(BASE, 'wof_sync_report.md')
LIST_URL = 'https://www.worldothello.org/ratings'
T_URL = 'https://www.worldothello.org/ratings/tournament?tournamentID={}'
ARCHIVES = [os.path.join(PROJECT, 'wof_results', '*', '*.ELO'),
            os.path.join(PROJECT, 'pipeline_repo', 'xot_data', '*.ELO')]
GAME_RE = re.compile(r'^\s*(\d+)\s+\((\d+)\)\s*[<>=]\s*\((\d+)\)\s+(\d+)', re.M)
HEAD_RE = re.compile(r'^%_%\s*(\d+),\s*([^,]+),\s*([^,]+),', re.M)


def get(url, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            return urllib.request.urlopen(req, timeout=20).read().decode('utf-8', 'replace')
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(2)


def tournament_page(tid, refresh=False):
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, f'{tid}.html')
    if refresh or not os.path.exists(path) or os.path.getsize(path) == 0:
        open(path, 'w', encoding='utf-8').write(get(T_URL.format(tid)))
    return open(path, encoding='utf-8').read()


def latest_list():
    """Newest list: (date or '', [(date, tid, name)] of 'Latest included tournaments')."""
    t = get(LIST_URL)
    d = re.search(r'<option[^>]*selected[^>]*>\s*([0-9-]+)', t) or re.search(r'Latest included tournaments.*?(\d{4}-\d{2}-\d{2})', t, re.S)
    inc = re.findall(r'(\d{4}-\d{2}-\d{2}):\s*<a class="link" href="/ratings/tournament\?tournamentID=(\d+)">([^<]*)', t)
    return (d.group(1) if d else ''), [(a, int(b), c.strip()) for a, b, c in inc]


def parse_wof(t):
    """-> dict(title, date, name, ftd, games[(id, s, s, id)], unmapped{names})."""
    m = re.search(r'<a class="tourName"[^>]*>(.*?)</a>', t, re.S)
    if not m:
        return None
    title = re.sub(r'<[^>]+>|\s+', ' ', html.unescape(m.group(1))).strip()
    date = title[:10].replace('-', '')
    name = title.split(':', 1)[1].rsplit('(', 1)[0].strip() if ':' in title else title
    plain = html.unescape(re.sub(r'<[^>]+>', '', t))
    name2id = {}
    for pid, sn, fn in re.findall(r'^\s*\+?(\d+),\s*([^,]+),\s*([^,]+),\s*[A-Z]{3},', plain, re.M):
        name2id[f'{sn.strip().upper()} {fn.strip()}'.lower()] = pid
    for pid, nm in re.findall(r'playerID=(\d+)">([^<(]*)', t):
        name2id.setdefault(' '.join(nm.split()).lower(), pid)
    i = t.find('Here are all results')
    games, unmapped = [], set()
    for row in re.findall(r'<tr.*?</tr>', t[i:], re.S) if i > 0 else []:
        line = html.unescape(re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', row))).strip()
        # 'A won against B' (no score) = a 32-32 draw decided as a win (JOA o0/x0); key it 32-32 like our files.
        line = re.sub(r' won against ', ' 32-32 ', line)
        g = re.match(r'(.+?) (\d\d)-(\d\d) (.+)$', line)
        if not g:
            continue
        a, b = g.group(1).lower(), g.group(4).lower()
        ia, ib = name2id.get(a), name2id.get(b)
        unmapped |= {x for x, y in ((a, ia), (b, ib)) if not y}
        games.append((ia or a, int(g.group(2)), int(g.group(3)), ib or b))
    ftd = re.search(r'flipthedisc\.com/live/(\d+)', t)
    return dict(title=title, date=date, name=name, ftd=ftd and ftd.group(1),
                games=games, unmapped=unmapped)


_ARCH = None


def archive():
    global _ARCH
    if _ARCH is None:
        _ARCH = []
        for pat in ARCHIVES:
            for f in glob.glob(pat):
                s = open(f, encoding='utf-8', errors='replace').read()
                ftd = re.search(r'flipthedisc\.com/live/(\d+)', s)
                _ARCH.append(dict(path=f, base=os.path.basename(f), text=s, ftd=ftd and ftd.group(1)))
    return _ARCH


def our_games(rec):
    names = {m.group(1): f'{m.group(2).strip()} {m.group(3).strip()}' for m in HEAD_RE.finditer(rec['text'])}
    return [(a, int(x), int(y), b) for a, x, y, b in GAME_RE.findall(rec['text'])], names


def key(a, x, y, b):
    return frozenset([(a, x), (b, y)])


def match(w):
    arch = archive()
    if w['ftd']:
        c = [r for r in arch if r['ftd'] == w['ftd']]
        if c:
            return c[0]
    exact = [r for r in arch if r['base'][:8] == w['date'] and r['base'][9:-4].lower() == w['name'].replace(' ', '_').lower()]
    if exact:
        return exact[0]
    same_day = [r for r in arch if r['base'][:8] == w['date']]
    best, score = None, None
    W = Counter(key(*g) for g in w['games'])
    for r in same_day:
        O = Counter(key(*g) for g in our_games(r)[0])
        common = sum((W & O).values())
        if common and (score is None or common > score):
            best, score = r, common
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--from', dest='lo', type=int)
    ap.add_argument('--to', dest='hi', type=int)
    ap.add_argument('--verbose', action='store_true')
    ap.add_argument('--no-save', action='store_true')
    ap.add_argument('--refresh', action='store_true', help='refetch cached tournament pages')
    a = ap.parse_args()
    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    list_date, included = latest_list()
    hi = a.hi or max([t for _, t, _ in included] + [state.get('last_id', 0)])
    lo = a.lo or state.get('last_id', hi - 30) + 1
    out = [f'# WOF list sync: list {list_date or "?"}, tournaments {lo}-{hi}', '',
           '| WOF id | Date | Tournament | WOF games | Our file | Our games | Only WOF | Only ours |',
           '|---|---|---|---|---|---|---|---|']
    details, missing, newest_ok = [], [], state.get('last_id', 0)
    for tid in range(lo, hi + 1):
        try:
            w = parse_wof(tournament_page(tid, a.refresh))
        except Exception as e:
            print(f'{tid}: fetch failed ({e})', file=sys.stderr)
            continue
        if not w or not w['games']:
            continue
        newest_ok = max(newest_ok, tid)
        r = match(w)
        if not r:
            missing.append(w)
            out.append(f"| {tid} | {w['date']} | {w['name']} | {len(w['games'])} | **MISSING** | | | |")
            continue
        og, names = our_games(r)
        W, O = Counter(key(*g) for g in w['games']), Counter(key(*g) for g in og)
        ow, oo = W - O, O - W
        flag = '' if not ow and not oo else ' ⚠'
        out.append(f"| {tid} | {w['date']} | {w['name']} | {len(w['games'])} | {r['base']} | {len(og)} | "
                   f"{sum(ow.values())} | {sum(oo.values())}{flag} |")
        if ow or oo:
            d = [f"### {tid} {w['name']} vs {r['base']}"]
            for k in ow.elements():
                d.append('- only WOF: ' + ' vs '.join(f'{p} ({s})' for p, s in sorted(k, key=str)))
            for k in oo.elements():
                d.append('- only ours: ' + ' vs '.join(f'{names.get(p, p)} [{p}] ({s})' for p, s in sorted(k, key=str)))
            if w['unmapped']:
                d.append(f"- WOF names without an id on the page: {', '.join(sorted(w['unmapped']))}")
            details.append('\n'.join(d))
    out += ['', f'Missing events: {len(missing)}.', '']
    for w in missing:
        how = (f"FTD {w['ftd']}: fetch + ftd_to_elo.convert({w['ftd']}, synthetic_ids=True)" if w['ftd']
               else f"python wof_page_to_elo.py <tid> {w['date']}_{w['name'].replace(' ', '_')}.ELO")
        out.append(f"- {w['date']} {w['name']} ({len(w['games'])} games): {how}")
    out += ['', '## Differences', ''] + (details or ['None.'])
    open(REPORT, 'w', encoding='utf-8').write('\n'.join(out) + '\n')
    print('\n'.join(out[:4 + (hi - lo + 1)]) if a.verbose else f'Report: {REPORT}')
    print(f'{len(missing)} missing, {len(details)} with differences')
    if not a.no_save and newest_ok:
        state['last_id'] = newest_ok
        state['list_date'] = list_date
        json.dump(state, open(STATE, 'w'), indent=1)


if __name__ == '__main__':
    main()
