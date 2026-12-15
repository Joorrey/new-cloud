#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""基于 data/core_data.json 重算七板龙头与陪跑/跟风/补涨梯队（纯本地，无需联网）。

供 update.py 每周调用，也可单独执行：python rebuild_board7.py
"""
import json, os, collections, statistics


def rebuild(data_dir):
    core = json.load(open(os.path.join(data_dir, 'core_data.json'), encoding='utf-8'))
    univ = core['universe']
    td = core['trading_days']
    day_index = {d: i for i, d in enumerate(td)}
    segments = core['segments']
    daily = core['daily']
    industry = {k: tuple(v) for k, v in
                json.load(open(os.path.join(data_dir, 'industry.json'), encoding='utf-8')).items()
                if v and v[0]}
    START, END = core['meta']['start'], td[-1]

    zt_days = {c: set(d) for c, d in core['zt'].items()}
    daily_zt = {d: set(cs) for d, cs in daily.items()}

    segs_by_code = {}
    for c, ss in segments.items():
        segs_by_code[c] = [{'dates': s['days'], 'n': s['n']} for s in ss if len(s['days']) >= 1]

    def tier_of(code, name, seg):
        if 'ST' in str(name).upper():
            return '5cm(ST)'
        if code.startswith('bj'):
            return '30cm'
        if code.startswith('sh688') or code.startswith('sz30'):
            return '20cm'
        return '10cm'

    events = []
    for code, ss in segs_by_code.items():
        for s in ss:
            ds = s['dates']
            if len(ds) >= 7 and START <= ds[6] <= END:
                i0, iL = day_index.get(ds[0]), day_index.get(ds[-1])
                if i0 is None or iL is None:
                    continue
                brk_i = iL + 1
                events.append({
                    'code': code, 'name': univ.get(code, code), 'dates': ds,
                    'tier': tier_of(code, univ.get(code, ''), s),
                    'boards': len(ds), 'first': ds[0], 'seventh': ds[6], 'last': ds[-1],
                    'break': td[brk_i] if brk_i < len(td) else None,
                    'brk_i': brk_i, 'i0': i0, 'iL': iL,
                })
    primary = {}
    for e in events:
        old = primary.get(e['code'])
        if old is None or e['boards'] > old['boards'] or (e['boards'] == old['boards'] and e['first'] < old['first']):
            primary[e['code']] = e
    prim = sorted(primary.values(), key=lambda e: e['first'])

    def node_of(f, ev):
        board_of = {d: k + 1 for k, d in enumerate(ev['dates'])}
        fi = day_index.get(f)
        if fi is None:
            return '周期外'
        if f < ev['first']:
            return '首板前%d日' % (ev['i0'] - fi)
        if f in board_of:
            return '龙头第%d板' % board_of[f]
        if f <= ev['last']:
            return '龙头板期内'
        if ev['break'] and f >= ev['break']:
            return '断板后第%d日' % (fi - ev['brk_i'] + 1)
        return '周期外'

    leaders = []
    for ev in prim:
        L, leader = ev['boards'], ev['code']
        i0, iL = ev['i0'], ev['iL']
        brk_i, brk = ev['brk_i'], ev['break']
        lset = set(ev['dates'])
        third = ev['dates'][min(2, L - 1)]
        fourth = ev['dates'][min(3, L - 1)]
        win_lo = max(0, i0 - 3)
        win_hi = min(len(td) - 1, (brk_i if brk else iL) + 12)
        window = td[win_lo:win_hi + 1]
        cand = set()
        for d in window:
            cand |= daily_zt.get(d, set())
        cand.discard(leader)
        rel = {'陪跑': [], '跟风': [], '补涨': []}
        for c in cand:
            csegs = [s for s in segs_by_code.get(c, [])
                     if s['dates'][-1] >= window[0] and s['dates'][0] <= window[-1]]
            if not csegs:
                continue

            def inter(s):
                return [d for d in s['dates'] if win_lo <= day_index.get(d, -1) <= win_hi]
            chosen = max(csegs, key=lambda s: len(inter(s)))
            ids = inter(chosen)
            if not ids:
                continue
            f = chosen['dates'][0]
            h = len(ids)
            overlap = len(set(ids) & lset)
            fi = day_index.get(f)
            if fi is None:
                continue
            pre_clean = not any(pd in zt_days.get(c, set()) for pd in td[max(0, fi - 5):fi])
            wzt = len(zt_days.get(c, set()) & set(window))
            ci = industry.get(c, ('', ''))[0]
            li = industry.get(leader, ('', ''))[0]
            same = bool(li) and bool(ci) and li == ci
            role = None
            if f <= third and (h >= 4 or overlap >= max(2, L - 3)) and (same or overlap >= 3):
                role = '陪跑'
            elif brk and f >= brk and pre_clean and h >= 2 and (same or wzt >= 3):
                role = '补涨'
            elif fourth <= f <= ev['last'] and h <= 3 and (same or overlap >= 2):
                role = '跟风'
            if not role:
                continue
            rel[role].append({
                'code': c, 'name': univ.get(c, c), 'first': f,
                'node': node_of(f, ev), 'h': h, 'overlap': overlap,
                '_score': (1 if same else 0, overlap, h),
            })
        for role in rel:
            rel[role].sort(key=lambda r: (-r['_score'][0], -r['_score'][1], -r['_score'][2], r['first']))
            rel[role] = [{k: v for k, v in r.items() if k != '_score'} for r in rel[role][:10]]
        leaders.append({
            'code': ev['code'], 'name': ev['name'], 'tier': ev['tier'], 'max': ev['boards'],
            'first': ev['first'], 'd7': ev['seventh'], 'last': ev['last'], 'end': ev['break'],
            '陪跑': rel['陪跑'], '跟风': rel['跟风'], '补涨': rel['补涨'],
        })

    path = os.path.join(data_dir, 'board7.json')
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump({'leaders': leaders}, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, path)
    return len(leaders)


if __name__ == '__main__':
    d = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
    n = rebuild(d)
    print('board7 leaders:', n)
