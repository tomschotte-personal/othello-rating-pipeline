"""Player and tournament pages: build the JSON data behind site/player.html and
site/tournament.html.

Replays the rating engine game by game (same games, order, bootstrap and K
rules as world_fide.compute_for_date up to the last month close), so every
game carries its calculation: both ratings before the game, expected score, K
and the change. Disc scores, rounds and colors come from the .ELO lines.

Usage:
  python site_build.py --bel-top 10 --tournaments <file stem> [...]
  python site_build.py --players 2795 270069 --tournaments ...
Writes site/data/players/<id>.json, site/data/tournaments/<stem>.json and
site/data/index.json (which pages exist, so pages only link to built pages).
"""
import argparse
import ast
import csv
import glob
import json
import math
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(BASE)
sys.path.insert(0, BASE)
sys.path.insert(0, PROJECT)
sys.stdout.reconfigure(encoding='utf-8')

import fide_rating, world_fide                     # noqa: E402
fide_rating.INITIAL_RATING = 1800
world_fide.INITIAL_RATING = 1800
world_fide.PRIOR_RATING = 1800
from bel_rating import parse_joueurs                # noqa: E402
from fide_rating import k_factor, expected_score, HIGH_RATING_FLOOR  # noqa: E402
from world_fide import (collect_all_games_global_chrono, get_program_ids,  # noqa: E402
                        pass1_seed_ratings, bootstrap_initial_ratings, BOOTSTRAP_GAMES)

SITE = os.path.join(BASE, 'site')
DATA = os.path.join(SITE, 'data')
CALC_FROM = datetime(2010, 1, 1)   # per-game calculations shown from here (Tom, 2026-12-05)
_m = re.search(r'BASELINE_DATE = datetime\((\d+), (\d+), (\d+)\)',
               open(os.path.join(BASE, 'shift1800_live.py'), encoding='utf-8').read())
BASELINE = datetime(*map(int, _m.groups()))   # last month close, read from shift1800_live.py
MODERN = re.compile(r'\s*(\d+)\s*\(\s*(\d+)\s*\)\s*([><=])\s*\(\s*(\d+)\s*\)\s*(\d+)\s*([BW]?)')
LEGACY = re.compile(r'\s*(\d+)\s+([><=])\s+(\d+)\s*$')
HEAD = re.compile(r'^%_%\s*\+?\s*(-?\d+),\s*([^,]*),\s*([^,]*),\s*([^,]*),\s*([\d.]+)\s*,\s*(\d+)')  # '+id' = new player
ROUND = re.compile(r'^%\s*Round:?\s*(\d+)', re.I)


def continent_map():
    """COUNTRY_TO_CONTINENT / CONTINENT_NAMES from shift1800_html.py without running it."""
    src = open(os.path.join(BASE, 'shift1800_html.py'), encoding='utf-8').read()
    out = []
    for name in ('COUNTRY_TO_CONTINENT', 'CONTINENT_NAMES', 'COUNTRY_TO_ISO2'):
        m = re.search(name + r' = (\{.*?\n\})', src, re.S)
        out.append(ast.literal_eval(m.group(1)))
    return out


def fide_dp(p):
    if p <= 0:
        return -800.0
    if p >= 1:
        return 800.0
    return max(-800.0, min(800.0, -400 * math.log10(1 / p - 1)))


def parse_file(path):
    """Metadata, roster and games (discs, round), in parse_elo_file order so seq lines up."""
    meta = {'stem': os.path.basename(path)[:-4], 'roster': [], 'games': [], 'links': []}
    raw = open(path, 'rb').read()
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        text = raw.decode('latin-1')
    rnd = 0
    for line in text.splitlines():
        m = re.match(r'%%(Tournament|Country|Date):\s*(.*)', line)
        if m:
            meta[m.group(1).lower()] = m.group(2).strip()
            continue
        if line.startswith('%'):
            for url in re.findall(r'https?://[^\s,)]+', line):
                if url not in meta['links']:
                    meta['links'].append(url)
        m = HEAD.match(line)
        if m:
            meta['roster'].append(dict(id=int(m.group(1)), sn=m.group(2).strip(), fn=m.group(3).strip(),
                                       c=m.group(4).strip(), score=float(m.group(5)), discs=int(m.group(6))))
            continue
        m = re.match(r'^%_%\s*\+?\s*(-?\d+),(.*)$', line)
        if m:   # malformed roster line (missing comma, extra empty field, no score): lenient parse
            parts = [x.strip() for x in m.group(2).split(',')]
            rest = ' '.join(parts[2:])
            cc = next((x for x in parts[2:] if re.fullmatch(r'[A-Za-z]{1,3}', x)), '')
            nums = re.findall(r'(?<![\w.])(\d+(?:\.\d+)?)(?![\w.])', rest)
            meta['roster'].append(dict(id=int(m.group(1)), sn=parts[0] if parts else '', fn=parts[1] if len(parts) > 1 else '',
                                       c=cc, score=float(nums[0]) if nums else None,
                                       discs=int(float(nums[1])) if len(nums) > 1 else None))
            continue
        m = ROUND.match(line)
        if m:
            rnd = int(m.group(1))
            continue
        m = MODERN.match(line)
        if m:
            meta['games'].append(dict(a=int(m.group(1)), da=int(m.group(2)), op=m.group(3),
                                      db=int(m.group(4)), b=int(m.group(5)), r=rnd))
            continue
        m = LEGACY.match(line)
        if m:
            meta['games'].append(dict(a=int(m.group(1)), da=None, op=m.group(2), db=None,
                                      b=int(m.group(3)), r=rnd))
    return meta


def replay(games, initial):
    """Pass 3 of compute_for_date (strict FIDE), keeping every calculation."""
    ratings, gp, e2400, rec = {}, defaultdict(int), defaultdict(bool), {}
    for g in games:
        a, b, res = g['a'], g['b'], g['result']
        ra = ratings.setdefault(a, initial.get(a, 1800))
        rb = ratings.setdefault(b, initial.get(b, 1800))
        ka = k_factor(ra, gp[a], e2400[a]) if gp[a] >= BOOTSTRAP_GAMES else 0
        kb = k_factor(rb, gp[b], e2400[b]) if gp[b] >= BOOTSTRAP_GAMES else 0
        ea, eb = expected_score(ra, rb), expected_score(rb, ra)
        sa, sb = (1.0, 0.0) if res == 1 else ((0.0, 1.0) if res == -1 else (0.5, 0.5))
        da, db = ka * (sa - ea), kb * (sb - eb)
        rec[(g['t'], g['seq'])] = dict(ra=ra, rb=rb, ea=ea, eb=eb, ka=ka, kb=kb, da=da, db=db)
        ratings[a], ratings[b] = ra + da, rb + db
        gp[a] += 1
        gp[b] += 1
        e2400[a] |= ratings[a] >= HIGH_RATING_FLOOR
        e2400[b] |= ratings[b] >= HIGH_RATING_FLOOR
    return rec, ratings


CHAMPS = os.path.join(PROJECT, 'champs', 'champs_data.json')
CHAMP_RE = [('woc', re.compile(r'(?i)world_othello_championship|_WOC_|_WOC$')),
            ('eoc', re.compile(r'(?i)_EOC|european_othello_championship')),
            ('apoc', re.compile(r'(?i)_APOC|asia.?pacific'))]
_CH = None


def champ_standings(stem):
    """Official places of a WOC/EOC/APOC edition (play-offs, shared places) from
    champs_data.json, or None. {pid: (place, place_to, swiss)}"""
    global _CH
    if _CH is None:
        _CH = json.load(open(CHAMPS, encoding='utf-8'))['championships'] if os.path.exists(CHAMPS) else {}
    if re.search(r'(?i)xot|women|youth|junior|team', stem):
        return None
    for kind, rx in CHAMP_RE:
        if rx.search(stem) and kind in _CH:
            ed = next((e for e in _CH[kind]['editions'] if e.get('year') == int(stem[:4])), None)
            if ed and ed.get('standings'):
                return {x['pid']: (x['place'], x.get('place_to') or x['place'], x.get('swiss'))
                        for x in ed['standings'] if x.get('pid')}
    return None


EGP_DIR = os.path.join(PROJECT, 'egp')
_EGP = None
_M = 'https://tomschotte-personal.github.io/worldothellorating/'
SITE_NAV = ('<nav class="site-nav">' + ''.join(f'<a href="{u}">{t}</a>' for u, t in [
    (_M, 'Standard rating'), ('https://tomschotte-personal.github.io/worldothelloratingxot/', 'XOT rating'),
    ('tournaments.html', 'Tournaments'), (_M + 'championships.html', 'Championships'), (_M + 'egp.html', 'EGP'),
    (_M + 'champions.html', 'National champions'), (_M + 'ratings.html', 'How the ratings work')]) + '</nav>')
_EGPK = {}


def egp_places(stem):
    """Official (shared) places of an EGP event from egp_results.csv, or None.
    {pid: (place, place_to, score)}; the event is found by date + 'egp'/'grand prix'/city in the stem."""
    global _EGP
    if _EGP is None:
        _EGP = {}
        path = os.path.join(EGP_DIR, 'egp_results.csv')
        if os.path.exists(path):
            stems = [os.path.basename(f)[:-4] for f in glob.glob(os.path.join(PROJECT, 'wof_results', '*', '*.ELO'))]
            ev = defaultdict(dict)
            for r in csv.DictReader(open(path, encoding='utf-8')):
                if r['place'] and r['wof_id']:
                    ev[(r['date'], r['city'])][int(r['wof_id'])] = (
                        int(r['place']), int(r['place_to'] or r['place']), float(r['score']) if r['score'] else None)
            files = {os.path.basename(f)[:-4]: f for f in glob.glob(os.path.join(PROJECT, 'wof_results', '*', '*.ELO'))}
            bydate = defaultdict(list)
            for t in files:
                if t[:8].isdigit() and not re.search(r'(?i)xot|women|youth|junior|team', t):
                    bydate[t[:8]].append(t)
            for (d, city), pl in ev.items():
                # EGP dates in egp_results are often the last day; the file the first: +-3 days,
                # pick the file whose players overlap most (at least 60% of the EGP field).
                d0 = datetime.strptime(d, '%Y%m%d')
                cands = [t for k in range(-3, 4) for t in bydate.get((d0 + timedelta(days=k)).strftime('%Y%m%d'), [])]
                best, bo = None, 0
                for t in cands:
                    ids = set(int(x) for x in re.findall(r'\d+', open(files[t], encoding='utf-8', errors='replace').read()))
                    o = len(ids & set(pl)) / len(pl)
                    if o > bo:
                        best, bo = t, o
                if best and bo >= 0.6:
                    _EGP[best] = pl
                    _EGPK[(d, city)] = best
    return _EGP.get(stem)


def official_places(stem):
    """WOC/EOC/APOC (champs_data) or EGP (egp_results) official places, shared outside
    the final stage; None for other tournaments (they keep exact places)."""
    return champ_standings(stem) or egp_places(stem)
NC_HTML = os.path.join(BASE, 'champions.html')
CH_KINDS = ['woc', 'eoc', 'apoc', 'naoc', 'saoc', 'panam', 'waoc', 'aoc']


def norm_name(n):
    import unicodedata
    n = unicodedata.normalize('NFKD', n).encode('ascii', 'ignore').decode().lower()
    return ' '.join(sorted(re.findall(r'[a-z]+', n)))


def compact(n):
    """Letters only, word order kept: 'Ken-Ichi Ishii' == 'Kenichi Ishii'."""
    import unicodedata
    n = unicodedata.normalize('NFKD', n).encode('ascii', 'ignore').decode().lower()
    return '#' + ''.join(re.findall(r'[a-z]', n))


def championships_index(stems_by_year, name_index):
    """pid -> championship record: WOC/confederation editions (place, Swiss score,
    women/youth places), EGP events and seasons, national titles."""
    import csv
    out = defaultdict(lambda: {'ch': [], 'egp': None, 'nc': None})
    reps = defaultdict(set)        # countries a player represented (championships, EGP)
    data = json.load(open(CHAMPS, encoding='utf-8')) if os.path.exists(CHAMPS) else {'championships': {}}
    for kind in CH_KINDS:
        c = data['championships'].get(kind)
        if not c:
            continue
        for ed in c['editions']:
            y = ed.get('year')
            cats = defaultdict(dict)
            for cat in ('women', 'youth'):
                for x in (ed.get('categories') or {}).get(cat, []) or []:
                    if x.get('pid'):
                        cats[x['pid']][cat] = x.get('place')
            stem = next((t for t in stems_by_year.get(y, []) if champ_kind(t) == kind), None)
            n = len(ed.get('standings') or [])
            for x in ed.get('standings') or []:
                if not x.get('pid'):
                    continue
                reps[x['pid']].add(x.get('cc'))
                out[x['pid']]['ch'].append(dict(k=kind, kn=c.get('short') or kind.upper(), y=y,
                                                city=ed.get('city', ''), p0=x.get('place'),
                                                p1=x.get('place_to') or x.get('place'), sw=x.get('swiss'),
                                                n=n, cat=cats.get(x['pid'], {}), t=stem))
    # EGP: events from egp_results.csv; season = sum of the best N results (egp_seasons_ref).
    res_path = os.path.join(EGP_DIR, 'egp_results.csv')
    if os.path.exists(res_path):
        best = {r['season']: int(r['best_n'] or 3) for r in csv.DictReader(open(os.path.join(EGP_DIR, 'egp_seasons_ref.csv'), encoding='utf-8'))}
        running = {r['season'] for r in csv.DictReader(open(os.path.join(EGP_DIR, 'egp_seasons_ref.csv'), encoding='utf-8')) if r.get('running')}
        rows = list(csv.DictReader(open(res_path, encoding='utf-8')))
        per_season = defaultdict(lambda: defaultdict(list))
        for r in rows:
            if not r['wof_id']:
                continue
            pid = int(r['wof_id'])
            reps[pid].add(r['country'])
            pts = float(r['points'] or 0)
            per_season[r['season']][pid].append(pts)
            e = out[pid]
            if e['egp'] is None:
                e['egp'] = {'ev': [], 'se': []}
            d = r['date']
            egp_places('')
            stem = _EGPK.get((d, r['city']))
            e['egp']['ev'].append(dict(s=r['season'], d=f'{d[:4]}-{d[4:6]}-{d[6:]}', city=r['city'],
                                       p0=int(r['place']) if r['place'] else None,
                                       p1=int(r['place_to'] or r['place'] or 0) or None,
                                       pts=pts, t=stem))
        for season, pl in per_season.items():
            n = best.get(season, 3)
            tot = {pid: sum(sorted(v, reverse=True)[:n]) for pid, v in pl.items()}
            # tie-break on equal best-N totals: the next results (N+1th, N+2th, ...) decide
            # (2016: Tom = Takuji Kashiwabara on best 4, Takuji won on the 5th result)
            tb = {pid: tuple(sorted(v, reverse=True)[n:]) + (0,) * 30 for pid, v in pl.items()}
            order = sorted(tot.items(), key=lambda kv: (-kv[1], tuple(-x for x in tb[kv[0]])))
            rank = 0
            for i, (pid, t) in enumerate(order):
                if i == 0 or (t, tb[pid]) != (order[i - 1][1], tb[order[i - 1][0]]):
                    rank = i + 1
                out[pid]['egp']['se'].append(dict(s=season, pts=t, rank=rank, n=len(order), best=n, run=season in running))
    # National titles: champions.html DATA (names only), matched on name AND country
    # (current WOF country or any country the player represented in a championship).
    if os.path.exists(NC_HTML):
        m = re.search(r'const DATA = (\{.*?\});\s*$', open(NC_HTML, encoding='utf-8').read(), re.S | re.M)
        if m:
            name2cc = {v: k for k, v in data.get('countries', {}).items()}
            name2cc.update({'The Netherlands': 'NLD', 'USA': 'USA', 'United Kingdom': 'GBR', 'South Korea': 'KOR',
                            'Ivory Coast': 'CIV', 'Czech Republic': 'CZE', 'Hong Kong': 'HKG', 'Taiwan': 'TWN',
                            'Russia': 'RUS', 'Iran': 'IRN', 'Belarus': 'BLR', 'Iceland': 'ISL', 'Indonesia': 'IDN',
                            'Pakistan': 'PAK', 'Sri Lanka': 'LKA', 'South Africa': 'ZAF', 'Greece': 'GRC'})
            nc = json.loads(m.group(1))
            import csv
            ali_path = os.path.join(BASE, 'nc_aliases.csv')     # Tom-confirmed name -> WOF id
            ali = {(r['name'], r['country']): int(r['wof_id'])
                   for r in csv.DictReader(open(ali_path, encoding='utf-8'))} if os.path.exists(ali_path) else {}
            for p in nc.get('players', []):
                if (p['name'], p['country']) in ali:
                    rec = out[ali[(p['name'], p['country'])]]
                    rec['nc'] = (rec['nc'] or []) + [dict(c=p['country'], n=p['n'], years=p['years'])]
                    continue
                cc = name2cc.get(p['country'])
                cands = name_index.get(norm_name(p['name'])) or name_index.get(compact(p['name']), [])
                cands = list(dict.fromkeys(cands))
                # a unique name is enough; the country only separates namesakes
                ok = [c[0] for c in cands] if len(cands) == 1 else                      [pid for pid, pcc in cands if cc and (cc == pcc or cc in reps[pid])]
                if len(ok) == 1:
                    rec = out[ok[0]]
                    rec['nc'] = (rec['nc'] or []) + [dict(c=p['country'], n=p['n'], years=p['years'])]
    # Japanese titles on the level of the All Japan championship: Meijin and Ouza-sen
    # (jp_titles.csv, from othello.org/congrats/champions.html; Tom 2026-12-07)
    jp = os.path.join(BASE, 'jp_titles.csv')
    if os.path.exists(jp):
        per = defaultdict(lambda: defaultdict(list))
        for r in csv.DictReader(open(jp, encoding='utf-8')):
            per[int(r['wof_id'])][r['title']].append(r['year'])
        for pid, titles in per.items():
            for title in ('Meijin', 'Ouza'):
                ys = sorted(titles.get(title, []))
                if ys:
                    rec = out[pid]
                    rec['nc'] = (rec['nc'] or []) + [dict(c='Japan', t=f'{title} of Japan', n=len(ys), years=', '.join(ys))]
    return out


def champ_kind(stem):
    if re.search(r'(?i)xot|women|youth|junior|team', stem):
        return None
    for kind, rx in CHAMP_RE:
        if rx.search(stem):
            return kind
    return None


# Series that changed names over the years (file stems differ per source).
SERIES_ALIAS = [(re.compile(r'(?i)^(?!.*(xot|women|youth|junior|team)).*(world othello championship|^woc$)'), 'woc'),
                (re.compile(r'(?i)^(?!.*(xot|women|youth|junior|team)).*(european othello championship|^eoc$)'), 'eoc'),
                (re.compile(r'(?i)^(?!.*(xot|women|youth|junior|team)).*(asia.?pacific othello championship|^apoc$)'), 'apoc'),
                (re.compile(r'(?i)belgian (othello )?championship|^ch belgi(um|que)$'), 'ch belgium'),
                (re.compile(r'(?i)dutch (othello )?championship|^ch netherlands$|^nk\b'), 'ch netherlands')]


def series_key(stem):
    n = stem[9:] if stem[8:9] == '_' else stem
    n = re.sub(r'(?i)\b(19|20)\d\d\b|\b\d+(st|nd|rd|th)?\b|\bday \d\b', ' ', n.replace('_', ' ').replace('-', ' '))
    n = re.sub(r'\s+', ' ', n).strip().lower()
    for rx, key in SERIES_ALIAS:
        if rx.search(n):
            return key
    return n


def pretty(stem, meta=None):
    if meta and meta.get('tournament'):
        return meta['tournament'].replace('_', ' ')
    n = stem[9:] if stem[8:9] == '_' else stem
    return n.replace('_', ' ')


def standings(meta):
    """Roster order when it is already a ranking (score non-increasing), else score/discs."""
    acc = {}                        # score and discs from the games (fallback)
    for g in meta['games']:
        sa = {'>': 1.0, '<': 0.0, '=': 0.5}[g['op']]
        for pid, sc, ds in ((g['a'], sa, g['da']), (g['b'], 1 - sa, g['db'])):
            r = acc.setdefault(pid, dict(id=pid, sn='', fn='', c='', score=0.0, discs=0))
            r['score'] += sc
            r['discs'] += ds or 0
    ro = [dict(p) for p in meta['roster']]
    if not ro:                      # old files without a roster
        ro = list(acc.values())
    else:
        # roster lines without a usable score, and players who played but are not in the
        # roster (malformed header lines) -> filled in from their games
        for p in ro:
            if p.get('score') is None:
                p['score'] = acc.get(p['id'], {}).get('score', 0.0)
            if p.get('discs') is None:
                p['discs'] = acc.get(p['id'], {}).get('discs', 0)
        have = {p['id'] for p in ro}
        ro += [dict(v) for k, v in acc.items() if k not in have]
    if any(ro[i]['score'] < ro[i + 1]['score'] for i in range(len(ro) - 1)):
        ro = sorted(ro, key=lambda p: (-p['score'], -p['discs']))
    out, place = [], 0
    for i, p in enumerate(ro):
        if i == 0 or (p['score'], p['discs']) != (ro[i - 1]['score'], ro[i - 1]['discs']):
            place = i + 1
        out.append(dict(p, place=place))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--players', nargs='*', type=int, default=[])
    ap.add_argument('--bel-top', type=int, default=0)
    ap.add_argument('--tournaments', nargs='*', default=[])
    ap.add_argument('--all', action='store_true', help='every player and every tournament')
    a = ap.parse_args()

    joueurs = parse_joueurs()
    games = [g for g in collect_all_games_global_chrono(exclude_pids=get_program_ids(joueurs))
             if g['date'] and g['date'] <= BASELINE]
    pass1_seed_ratings(games)
    initial = bootstrap_initial_ratings(games)
    rec, final = replay(games, initial)
    snap = json.load(open(os.path.join(BASE, f'world_fide_v2_shift1800_{BASELINE:%Y%m%d}.json'), encoding='utf-8'))
    diffs = [abs(final[p['id']] - p['rating']) for p in snap['players'] if p['id'] in final]
    print(f'replay vs {BASELINE:%Y-%m-%d} snapshot: {len(diffs)} players, max |diff| {max(diffs):.2f}')
    if max(diffs) > 0.06:
        sys.exit('replay does not match the engine - stop')

    files = {os.path.basename(p)[:-4]: p for p in glob.glob(os.path.join(PROJECT, 'wof_results', '*', '*.ELO'))}
    parsed = {}

    def pf(stem):
        if stem not in parsed:
            parsed[stem] = parse_file(files[stem]) if stem in files else None
        return parsed[stem]

    tdate, by_player, tgames = {}, defaultdict(list), defaultdict(list)
    for g in games:
        tdate[g['t']] = g['date']
        by_player[g['a']].append(g)
        by_player[g['b']].append(g)
        tgames[g['t']].append(g)
    series = defaultdict(list)
    for t in sorted(tdate, key=lambda t: (tdate[t], t)):
        series[series_key(t)].append(t)
    timeline = sorted(tdate, key=lambda t: (tdate[t], t))
    tpos = {t: i for i, t in enumerate(timeline)}

    c2c, cnames, iso2 = continent_map()
    inv = {v: k for k, v in iso2.items()}

    def cc3(x):
        x = (x or '').strip()
        if x.upper() in ('WO', 'WOF', 'INT', 'WORLD', ''):
            return ''
        return x.upper() if len(x) == 3 else inv.get(x.upper(), x)
    live = json.load(open(os.path.join(BASE, 'world_fide_live_shift1800.json'), encoding='utf-8'))
    lp = sorted(live['players'], key=lambda p: -p['rating'])
    rank_w = {p['id']: i + 1 for i, p in enumerate(lp)}
    rank_c, rank_k = {}, {}
    cnt_c, cnt_k = defaultdict(int), defaultdict(int)
    for p in lp:
        cnt_k[p['country']] += 1
        rank_k[p['id']] = cnt_k[p['country']]
        ct = c2c.get(p['country'])
        if ct:
            cnt_c[ct] += 1
            rank_c[p['id']] = cnt_c[ct]
    live_by = {p['id']: p for p in lp}

    xot = json.load(open(os.path.join(BASE, 'xot_rating.json'), encoding='utf-8'))
    xp = sorted(xot['players'], key=lambda p: -p['rating'])
    xrank = {p['id']: i + 1 for i, p in enumerate(xp)}
    xby = {p['id']: p for p in xp}
    xin = {p['id']: p for p in xot.get('inactive', [])}
    xsn = json.load(open(os.path.join(BASE, 'xot_snapshots.json'), encoding='utf-8'))
    xhist = defaultdict(list)
    for s in xsn['monthly']:
        for p in s['players']:
            xhist[p['id']].append([s['date'], round(p['rating'], 1)])

    _nm = {}

    def nm(pid):
        if pid not in _nm:
            _nm[pid] = _name(pid)
        return _nm[pid]

    def _name(pid):
        j = joueurs.get(pid) or {}
        sn, fn, c = (j.get('surname') or '').strip(), (j.get('firstname') or '').strip(), j.get('country') or ''
        if not sn or sn == '?':
            for t in (g['t'] for g in by_player.get(pid, [])[-3:]):
                m = pf(t)
                for r in (m['roster'] if m else []):
                    if r['id'] == pid:
                        sn, fn, c = r['sn'], r['fn'], c or r['c']
        sn = sn or '?'
        if sn == sn.upper():
            sn = sn.title()
        return f'{fn} {sn}'.strip(), c

    def game_row(g, me):
        """One game from me's side: ratings, expected, K, change, discs, round, color."""
        r = rec[(g['t'], g['seq'])]
        side_a = g['a'] == me
        line = None
        m = pf(g['t'])
        if m and g['seq'] < len(m['games']):
            line = m['games'][g['seq']]
        opp = g['b'] if side_a else g['a']
        s = {1: 1.0, -1: 0.0, 0: 0.5}[g['result']]
        s = s if side_a else 1 - s
        row = dict(o=opp, s=s, rd=line['r'] if line else 0,
                   col='B' if side_a else 'W')
        if line and line['da'] is not None:
            row['dm'], row['do'] = (line['da'], line['db']) if side_a else (line['db'], line['da'])
        if g['date'] >= CALC_FROM:
            row.update(rm=round(r['ra'] if side_a else r['rb']), ro=round(r['rb'] if side_a else r['ra']),
                       e=round(r['ea'] if side_a else r['eb'], 2), k=r['ka'] if side_a else r['kb'],
                       dr=round(r['da'] if side_a else r['db'], 1))
        return row

    def perf(rows):
        rated = [x for x in rows if 'ro' in x]
        if not rated:
            return None
        p = sum(x['s'] for x in rated) / len(rated)
        return round(sum(x['ro'] for x in rated) / len(rated) + fide_dp(p))

    players = list(a.players)
    if a.all:
        players = sorted(by_player)
        a.tournaments = sorted(tdate)
    if a.bel_top:
        players += [p['id'] for p in lp if p['country'] == 'BEL' and not p.get('provisional')][:a.bel_top]
    players = list(dict.fromkeys(players))
    tourn = list(dict.fromkeys(a.tournaments))
    os.makedirs(os.path.join(DATA, 'players'), exist_ok=True)
    os.makedirs(os.path.join(DATA, 'tournaments'), exist_ok=True)
    idx_path = os.path.join(DATA, 'index.json')
    idx = json.load(open(idx_path)) if os.path.exists(idx_path) and not a.all else {'players': [], 'tournaments': []}
    idx['all'] = bool(a.all)
    idx['players'] = sorted(set(idx['players']) | set(players))
    idx['tournaments'] = sorted(set(idx['tournaments']) | set(tourn))
    idx['iso2'] = iso2
    if a.all:                       # every page exists: no lists needed
        idx['players'], idx['tournaments'], idx['names'] = [], [], {}
    else:
        idx['names'] = {**idx.get('names', {}), **{str(p): nm(p)[0] for p in players},
                        **{t: pretty(t, pf(t)) for t in tourn}}
    json.dump(idx, open(idx_path, 'w', encoding='utf-8'), ensure_ascii=False)

    stems_by_year = defaultdict(list)
    for t in tdate:
        stems_by_year[tdate[t].year].append(t)
    name_index = defaultdict(list)
    for pid in by_player:
        name_index[norm_name(nm(pid)[0])].append((pid, nm(pid)[1]))
        _n = nm(pid)[0].split()
        name_index[compact(' '.join(_n))].append((pid, nm(pid)[1]))
        name_index[compact(' '.join(_n[-1:] + _n[:-1]))].append((pid, nm(pid)[1]))
    CH = championships_index(stems_by_year, name_index)

    # ---------------- players ----------------
    for pid in players:
        name, country = nm(pid)
        gl = by_player[pid]
        per_t = defaultdict(list)
        for g in gl:
            per_t[g['t']].append(g)
        years = defaultdict(list)
        graph = []
        peak = None
        opp_names = {}
        for t in sorted(per_t, key=lambda t: (tdate[t], t)):
            rows = [game_row(g, pid) for g in per_t[t]]
            m = pf(t)
            place = n_pl = None
            if m:
                st = standings(m)
                n_pl = len(st)
                place = next((x['place'] for x in st if x['id'] == pid), None)
                ch = official_places(t)
                if ch and pid in ch:
                    place = ch[pid][0]          # shared place: '32' for 32-45, like WOF
                    n_pl = len(ch)
            w = sum(x['s'] == 1 for x in rows)
            d = sum(x['s'] == 0.5 for x in rows)
            for x in rows:
                opp_names[x['o']] = nm(x['o'])
            entry = dict(t=t, n=pretty(t, m), d=tdate[t].strftime('%Y-%m-%d'), c=cc3((m or {}).get('country', '')),
                         pl=place, np=n_pl, g=len(rows), w=w, dr_=d, l=len(rows) - w - d,
                         sc=sum(x['s'] for x in rows), games=rows)
            if 'rm' in rows[0]:
                entry['r0'] = rows[0]['rm']
                entry['dr'] = round(sum(x['dr'] for x in rows), 1)
                entry['pf'] = perf(rows)
                after = round(entry['r0'] + entry['dr'], 1)
                graph.append([entry['d'], after, entry['n']])
                if peak is None or after > peak[0]:
                    peak = [after, entry['d']]
            years[tdate[t].year].append(entry)
        year_rows = []
        for y in sorted(years, reverse=True):
            ts = years[y]
            allg = [x for e in ts for x in e['games']]
            yr = dict(y=y, nt=len(ts), g=len(allg), w=sum(e['w'] for e in ts), dr_=sum(e['dr_'] for e in ts),
                      l=sum(e['l'] for e in ts), pf=perf(allg), ts=list(reversed(ts)))
            rated = [e for e in ts if 'r0' in e]
            if rated:
                yr['r0'] = rated[0]['r0']
                yr['r1'] = round(rated[-1]['r0'] + rated[-1]['dr'], 1)
            year_rows.append(yr)
        lv = live_by.get(pid)
        std = None
        if lv or pid in final:
            std = dict(r=round(lv['rating'] if lv else final[pid], 1), g=lv['games_played'] if lv else None,
                       prov=bool(lv and lv.get('provisional')), active=bool(lv), last=lv['last_played'] if lv else None,
                       rw=rank_w.get(pid), rc=rank_c.get(pid), rk=rank_k.get(pid),
                       cont=cnames.get(c2c.get(country, ''), ''), peak=peak)
            if lv and lv.get('log'):     # games after the month close (live overlay)
                graph.append([lv['last_played'], round(lv['rating'], 1), 'live'])
        xo = xby.get(pid) or xin.get(pid)
        xd = None
        if xo:
            xd = dict(r=round(xo['rating'], 1), g=xo['games_played'], prov=xo['games_played'] < 30,
                      active=pid in xby, rank=xrank.get(pid), last=xo.get('last_played'),
                      hist=xhist.get(pid, []), nt=len(xo.get('tournaments', [])))
        allrows = [x for y in year_rows for e in y['ts'] for x in e['games']]
        first = min(per_t, key=lambda t: (tdate[t], t)) if per_t else None
        out = dict(id=pid, n=name, c=country, std=std, xot=xd, graph=graph, years=year_rows,
                   on={k: list(v) for k, v in opp_names.items()},
                   champs=CH[pid] if pid in CH else None,
                   nt=len(per_t), ng=len(allrows), w=sum(x['s'] == 1 for x in allrows),
                   dr_=sum(x['s'] == 0.5 for x in allrows), l=sum(x['s'] == 0 for x in allrows),
                   first=first and [tdate[first].strftime('%Y-%m-%d'), first, pretty(first, pf(first))],
                   calc_from=CALC_FROM.strftime('%Y-%m-%d'), built=BASELINE.strftime('%Y-%m-%d'))
        json.dump(out, open(os.path.join(DATA, 'players', f'{pid}.json'), 'w', encoding='utf-8'),
                  ensure_ascii=False, separators=(',', ':'))
        if not a.all or len(players) < 50:
            print(f'player {pid} {name}: {len(per_t)} tournaments, {len(allrows)} games')

    # ---------------- tournaments ----------------
    for t in tourn:
        m = pf(t)
        if not m:
            print(f'tournament {t}: no file')
            continue
        tg = tgames.get(t, [])
        st = standings(m)
        per = defaultdict(list)
        for g in tg:
            per[g['a']].append(game_row(g, g['a']))
            per[g['b']].append(game_row(g, g['b']))
        rows = []
        for p in st:
            gr = per.get(p['id'], [])
            n, c = nm(p['id'])
            row = dict(pl=p['place'], id=p['id'], n=n, c=c or p['c'], sc=p['score'], ds=p['discs'], g=len(gr))
            if gr and 'rm' in gr[0]:
                row.update(r0=gr[0]['rm'], dr=round(sum(x['dr'] for x in gr), 1), pf=perf(gr))
            rows.append(row)
        ch = official_places(t)
        if ch:
            for r in rows:
                if r['id'] in ch:
                    p0, p1, sw = ch[r['id']]
                    r['pl'] = p0
                    if p1 != p0:
                        r['pt'] = p1
                    r['sw'] = sw
                    r['_k'] = p0
            rows.sort(key=lambda r: (r.get('_k', 999), -(r.get('sw') if r.get('sw') is not None else r['sc']), -r['sc']))
        rated = [r['r0'] for r in rows if 'r0' in r]
        rounds = defaultdict(list)
        names = {r['id']: r['n'] for r in rows}
        for i, gm in enumerate(m['games']):
            rounds[gm['r']].append(dict(a=gm['a'], b=gm['b'], da=gm['da'], db=gm['db'], op=gm['op']))
        for g in m['games']:
            for pid in (g['a'], g['b']):
                if pid not in names:
                    names[pid] = nm(pid)[0]
        sk = series[series_key(t)]
        i = sk.index(t) if t in sk else -1
        pos = tpos.get(t)

        def ref(s):
            return s and [s, pretty(s, pf(s)), tdate[s].strftime('%Y-%m-%d')]
        out = dict(t=t, n=pretty(t, m), d=tdate[t].strftime('%Y-%m-%d') if t in tdate else m.get('date'),
                   c=cc3(m.get('country', '')), links=m['links'], np=len(rows), ng=len(m['games']),
                   nr=len([r for r in rounds if r]), avg=round(sum(rated) / len(rated)) if rated else None,
                   st=rows, rounds=[dict(r=r, g=rounds[r]) for r in sorted(rounds)], names=names,
                   prev=ref(sk[i - 1]) if i > 0 else None, next=ref(sk[i + 1]) if 0 <= i < len(sk) - 1 else None,
                   tprev=ref(timeline[pos - 1]) if pos else None,
                   tnext=ref(timeline[pos + 1]) if pos is not None and pos < len(timeline) - 1 else None,
                   calc_from=CALC_FROM.strftime('%Y-%m-%d'), champ=bool(ch))
        json.dump(out, open(os.path.join(DATA, 'tournaments', f'{t}.json'), 'w', encoding='utf-8'),
                  ensure_ascii=False, separators=(',', ':'))
        if not a.all:
            print(f'tournament {t}: {len(rows)} players, {len(m["games"])} games')

    # templates + a simple index of the built pages
    import shutil
    for f in ('site.css', 'player.html', 'tournament.html'):
        shutil.copy(os.path.join(BASE, 'site_templates', f), os.path.join(SITE, f))
    if a.all:
        by_y = defaultdict(list)
        for t in sorted(tdate, key=lambda t: (tdate[t], t), reverse=True):
            by_y[tdate[t].year].append(t)
        body = ''.join(f'<h2>{y}</h2><ul>' + ''.join(
            f'<li><a href="tournament.html?t={t}">{tdate[t].strftime("%m-%d")} {pretty(t, pf(t))}</a></li>' for t in ts) + '</ul>'
            for y, ts in by_y.items())
        open(os.path.join(SITE, 'tournaments.html'), 'w', encoding='utf-8').write(
            '<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><title>All tournaments</title>'
            '<link rel="stylesheet" href="site.css"></head><body><div class="container">' + SITE_NAV.replace('href="tournaments.html"', 'href="tournaments.html" style="background:var(--head);color:#fff"') + '<h1>All tournaments</h1>'
            f'<div class="panel">{body}</div></div></body></html>')
        print(f'{len(players)} players, {len(tourn)} tournaments written')
        return
    li_p = ''.join(f'<li><a href="player.html?id={p}">{idx["names"].get(str(p), p)}</a></li>' for p in idx['players'])
    li_t = ''.join(f'<li><a href="tournament.html?t={t}">{t[:4]} {idx["names"].get(t, t)}</a></li>'
                   for t in sorted(idx['tournaments'], reverse=True))
    open(os.path.join(SITE, 'index.html'), 'w', encoding='utf-8').write(
        '<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><title>Players and tournaments</title>'
        '<link rel="stylesheet" href="site.css"></head><body><div class="container"><h1>Players and tournaments</h1>'
        f'<div class="cards"><div class="card"><h2>Players</h2><ul>{li_p}</ul></div>'
        f'<div class="card"><h2>Tournaments</h2><ul>{li_t}</ul></div></div></div></body></html>')


if __name__ == '__main__':
    main()
