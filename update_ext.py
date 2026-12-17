#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日盘后增量更新 data/ext_market.json（市场情绪 / 量能 / 综合强度）。

与历史序列完全同口径，只用公开腾讯行情批量快照（零第三方依赖）：
  涨停/跌停 = 与本地回测一致的收盘封板/封跌停判定（10/20/30cm 分档）
  上涨/下跌 = 全池涨跌幅 >0 / <0 计数；上涨占比 = 上涨/(上涨+下跌)×100
  市场量能 = 全池成交额(万元)求和 / 1e4 → 亿元（沪深京全A，同开盘啦「实际量能」）
  量能变化 = 当日 − 上一交易日；money_pct = 变化/上一交易日×100
  综合强度 = 100×(0.40 上涨广度 + 0.30 涨停占比 + 0.20 量能5日均值分 + 0.10 量能日变化分)

用行情时间戳的日期与时分秒做收盘闸门：未到 close_after(默认150000) 直接跳过，不写坏历史。
幂等：当日已存在且量能一致则跳过；--force 可重拉覆盖当日。
"""
import os, sys, json, argparse, datetime

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, 'data')
sys.path.insert(0, HERE)
import data_source as DS  # noqa: E402

CFG = os.path.join(HERE, 'config.json')
EXT = os.path.join(DATA, 'ext_market.json')
DTF = os.path.join(DATA, 'ext_dt.json')
DT_WIN = 10   # 逐票跌停名单云端保留近 10 个交易日，供前端补齐本地被清的增量


def log(m):
    print('[%s] %s' % (datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), m), flush=True)


def atomic(path, obj):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, path)


def clip(x, a=0.0, b=1.0):
    return max(a, min(b, x))


def rates(code):
    if code.startswith('bj'):
        return [0.30, 0.20, 0.10, 0.05]
    if code.startswith('sh688') or code.startswith('sz30'):
        return [0.20, 0.10, 0.05]
    return [0.10, 0.05]


def is_zt(prev, last, high, chg, ceiling):
    """收盘涨停：只用行情源官方涨停价 f[47]，不再推算理论价/给 5cm 档开口子。"""
    if any(x is None for x in (prev, last, high, chg, ceiling)) or prev <= 0:
        return False
    if abs(last - high) > 0.005 or abs(last - ceiling) > 0.005:
        return False
    r = (ceiling - prev) / prev
    return chg >= (r * 100 - 0.6)


def is_dt(prev, last, low, chg, floor):
    """收盘跌停：只用行情源官方跌停价 f[48]；与 is_zt 对称。
    旧版用 rates() 推算理论价 + 0.011 元容差，在 1 元附近低价股上 ≈1% 跌幅，
    会把 -3%~-8% 的票误判成 5cm/10cm 跌停（2026-12-17 校准）。"""
    if any(x is None for x in (prev, last, low, chg, floor)) or prev <= 0:
        return False
    if abs(last - low) > 0.005 or abs(last - floor) > 0.005:
        return False
    r = (prev - floor) / prev
    return chg <= -(r * 100 - 0.6)


def strength(rows, i):
    """按同一公式重算第 i 行（依赖前 5 行与上一行量能）。"""
    r = rows[i]
    up, dn, red, green, m = r[1], r[2], r[3], r[4], r[6]
    prev = rows[i - 1][6] if i > 0 else None
    chg = round(m - prev, 2) if prev else None
    pct = round(chg / prev * 100, 2) if prev and chg is not None else None
    ma5 = sum(x[6] for x in rows[i - 5:i]) / 5 if i >= 5 else None
    breadth = red / max(1, red + green)
    limit = up / max(1, up + dn)
    v5 = clip((m / ma5 - 0.7) / 0.6) if ma5 else 0.5
    vchg = clip(0.5 + 2 * (chg / prev)) if prev and chg is not None else 0.5
    s = round(100 * (0.40 * breadth + 0.30 * limit + 0.20 * v5 + 0.10 * vchg))
    r[7], r[8], r[9], r[11] = chg, pct, s, (round(ma5, 2) if ma5 else None)
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--force', action='store_true', help='重拉并覆盖当日')
    a = ap.parse_args()
    cfg = json.load(open(CFG, encoding='utf-8'))
    core = json.load(open(os.path.join(DATA, 'core_data.json'), encoding='utf-8'))
    codes = sorted(core['universe'])
    ext = json.load(open(EXT, encoding='utf-8'))
    rows = ext['rows']

    # 1) 收盘闸门：日期 + 时分秒
    day, pinfo = DS.probe_date(codes[:20])
    stime = str(pinfo.get('stamp_time') or '')
    close_after = str(cfg.get('close_after') or '150000').strip()
    if not day:
        log('跳过：无法确认行情日期')
        return {'ok': False, 'reason': 'NO_DATE'}
    if stime and len(stime) == 6 and stime < close_after:
        log('跳过：行情时间戳 %s 早于收盘时刻 %s（未收盘不写入）' % (stime, close_after))
        return {'ok': False, 'reason': 'NOT_CLOSED'}
    if day != rows[-1][0] and day < rows[-1][0]:
        log('跳过：行情日期 %s 早于已有末日 %s' % (day, rows[-1][0]))
        return {'ok': False, 'reason': 'STALE'}

    # 2) 全市场收盘快照
    snap, info = DS.fetch_tencent(
        codes, batch_size=int(cfg.get('tencent_batch', 400)),
        workers=int(cfg.get('tencent_workers', 8)),
        timeout=int(cfg.get('request_timeout', 120)))
    if len(snap) < len(codes) * 0.85:
        log('跳过：覆盖不足 %d/%d' % (len(snap), len(codes)))
        return {'ok': False, 'reason': 'COVERAGE_TOO_LOW'}
    if info.get('stamp_date') and info['stamp_date'] != day.replace('-', ''):
        log('快照日期 %s 与探针 %s 不一致，以快照为准' % (info['stamp_date'], day))
        d = info['stamp_date']
        day = '%s-%s-%s' % (d[:4], d[4:6], d[6:8])

    # 3) 统计
    up = dn = red = green = 0
    money = 0.0
    dt_list = []
    for c, r in snap.items():
        chg = r.get('chg')
        if chg is None and r.get('prev'):
            chg = (r['last'] / r['prev'] - 1) * 100
        if chg is not None:
            if chg > 0:
                red += 1
            elif chg < 0:
                green += 1
        if is_zt(r.get('prev'), r.get('last'), r.get('high'), chg, r.get('ceiling')):
            up += 1
        if is_dt(r.get('prev'), r.get('last'), r.get('low'), chg, r.get('floor')):
            dn += 1
            dt_list.append(c)
        money += (r.get('amount_wan') or 0) / 1e4      # 万元 → 亿元
    money = round(money, 2)
    ratio = round(red / max(1, red + green) * 100, 2)

    # 4) 追加/覆盖并重算派生列
    row = [day, up, dn, red, green, ratio, money, None, None, None, None, None]
    if rows and rows[-1][0] == day:
        if not a.force and abs(rows[-1][6] - money) < 0.5:
            log('数据已是最新（%s）：量能 %.2f 亿，涨停 %d / 跌停 %d' % (day, money, up, dn))
            return {'ok': True, 'reason': 'ALREADY_LATEST', 'day': day}
        rows[-1] = row
        log('覆盖当日 %s：量能 %.2f 亿' % (day, money))
    else:
        # 交易日必须晚于末日；缺席多日时只补最新一日，历史缺口由 bundle 侧补齐
        if day <= rows[-1][0]:
            log('跳过：日期未推进')
            return {'ok': False, 'reason': 'NOT_ADVANCING'}
        rows.append(row)
        log('追加 %s：涨停 %d / 跌停 %d / 上涨 %d / 下跌 %d / 量能 %.2f 亿'
            % (day, up, dn, red, green, money))
    for i in range(max(0, len(rows) - 6), len(rows)):
        strength(rows, i)
    ext['rows'] = rows
    ext['meta'].update({'end': day, 'days': len(rows),
                        'generated': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
                        'last_update_source': '腾讯行情批量快照（公开源）'})
    # 逐票跌停名单增量：前端判定版本升级/本地增量被清时，从这里补回历史日名单
    dt_obj = {'calcVer': 'limitprice2', 'source': '腾讯行情批量快照·官方跌停价 f[48]',
              'generated': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
              'dt': {}, 'approx': {}}
    if os.path.exists(DTF):
        try: dt_obj.update(json.load(open(DTF, encoding='utf-8')))
        except Exception: pass
    dt_obj['dt'][day] = sorted(dt_list)
    dt_obj['dt'] = dict(sorted(dt_obj['dt'].items())[-DT_WIN:])
    dt_obj['approx'] = {k: v for k, v in (dt_obj.get('approx') or {}).items() if k in dt_obj['dt']}
    dt_obj['generated'] = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
    atomic(DTF, dt_obj)
    log('逐票跌停名单 %s：%d 家（云端保留近 %d 日）' % (day, len(dt_list), len(dt_obj['dt'])))

    atomic(EXT, ext)
    last = rows[-1]
    log('完成：%s 量能 %.2f 亿 / 变化 %+.2f 亿 (%+.2f%%) / 综合强度 %d'
        % (day, last[6], last[7] or 0, last[8] or 0, last[9]))
    return {'ok': True, 'day': day, 'money': money, 'up': up, 'down': dn,
            'chg': last[7], 'strength': last[9]}


if __name__ == '__main__':
    r = main()
    print(json.dumps(r, ensure_ascii=False))
    sys.exit(0 if r.get('ok') else 0)   # 跳过不视为 workflow 失败
