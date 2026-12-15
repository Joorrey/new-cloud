#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""由 data/core_data.json 生成前端 data/bundle.json。由 GitHub Actions 在更新后调用。"""
import json, os, datetime
HERE = os.path.dirname(os.path.abspath(__file__))
D = os.path.join(HERE, 'data')

def L(n, d=None):
    try: return json.load(open(os.path.join(D, n), encoding='utf-8'))
    except Exception: return d if d is not None else {}

core = L('core_data.json'); q = L('meta_quote.json'); p = L('meta_profile.json')
h = L('meta_holder.json'); ind_raw = L('industry.json')
sw = {k: v[0] for k, v in ind_raw.items() if v and v[0]}
b7 = L('board7.json', {'leaders': []}); st = L('status.json', {})
univ = core['universe']; codes = sorted(univ); c2i = {c: i for i, c in enumerate(codes)}
td = core['trading_days']; t2i = {d: i for i, d in enumerate(td)}
price_map = core.get('last_price', {})

stocks = []
for c in codes:
    qq, pp, hh = q.get(c, {}), p.get(c, {}), h.get(c, {})
    price = price_map.get(c, qq.get('price'))
    shares = hh.get('shares') or pp.get('shares')
    if not shares and qq.get('mcap') and price: shares = qq['mcap'] * 1e8 / price
    mcap = qq.get('mcap')
    if shares and price: mcap = round(shares * price / 1e8, 2)
    stocks.append([c, univ[c], sw.get(c) or pp.get('industry') or '', pp.get('area', ''),
                   price, mcap, hh.get('h5'), qq.get('market', ''), shares])

ZT = [[] for _ in codes]
for c, ds in core['zt'].items():
    if c in c2i: ZT[c2i[c]] = [t2i[d] for d in ds if d in t2i]
SEG = [[] for _ in codes]
for c, ss in core['segments'].items():
    if c in c2i: SEG[c2i[c]] = [[t2i[s['start']], t2i[s['end']]] for s in ss if s['start'] in t2i and s['end'] in t2i]
DAILY = {}
for d, cs in core['daily'].items():
    if d in t2i: DAILY[str(t2i[d])] = [c2i[c] for c in cs if c in c2i]
BROAD = [int(k) for k, v in DAILY.items() if len(v) > 150]
QN = ['大唐电信','西安饮食','常山北明','华立股份','华映科技','格尔软件','拓维信息','四川长虹',
      '神州信息','金徽酒','竞业达','海能达','深圳华强','华胜天成','启明信息','圣龙股份']
order = {n: i for i, n in enumerate(QN)}
quick = [[c2i[c], univ[c]] for c in codes if univ[c] in QN]
quick.sort(key=lambda x: order.get(x[1], 99))

coverage = {
    'price': sum(1 for s in stocks if s[4] is not None),
    'mcap': sum(1 for s in stocks if s[5] is not None),
    'industry': sum(1 for s in stocks if s[2]),
    'area': sum(1 for s in stocks if s[3]),
    'h5': sum(1 for s in stocks if s[6] is not None),
}
bundle = {
    'meta': {'start': core['meta']['start'], 'end': td[-1],
             'tradingDays': len(td), 'ztDays': sum(len(x) for x in ZT),
             'coverage': coverage,
             'generated': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
             'live': True, 'mode': 'cloud'},
    'td': td, 'stocks': stocks, 'zt': ZT, 'seg': SEG, 'daily': DAILY,
    'broad': BROAD, 'quick': quick, 'board7': b7, 'industry': sw,
}
out = os.path.join(D, 'bundle.json')
tmp = out + '.tmp'
json.dump(bundle, open(tmp, 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
os.replace(tmp, out)
print('bundle.json 已生成：截止 %s，%d 只，%d 个涨停日样本' % (td[-1], len(stocks), bundle['meta']['ztDays']))
