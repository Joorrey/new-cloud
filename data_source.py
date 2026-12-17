#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公开行情数据源（可插拔、自动降级）。

主源  akshare  stock_zh_a_spot_sina   一次拿到全市场快照，含昨收/最高/最新价/涨跌幅，约 7 秒
备源  腾讯行情 qt.gtimg.cn 批量        零安装纯标准库，600 只/批约 0.07 秒，且带完整日期时间戳
兜底  本地 CSV  data/incoming/YYYY-MM-DD.csv
日历  akshare  calendar_trade_date_hist_sina（失败则按周末 + 腾讯日期戳校验）

三种源统一返回 {code: {'last','prev','high','chg'}}，由 update.py 用同一套 is_zt 判定涨停。
"""
import os, io, json, time, contextlib, urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36'}


def akshare_available():
    try:
        import akshare  # noqa: F401
        return True
    except Exception:
        return False


def _num(x):
    try:
        if x is None or x == '' or x == '-':
            return None
        return float(x)
    except (TypeError, ValueError):
        return None


def fetch_akshare(codes, timeout=90):
    """akshare 新浪全市场快照。返回 (data, info)。"""
    import akshare as ak
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        df = ak.stock_zh_a_spot_sina()
    out, seen = {}, 0
    for row in df.itertuples(index=False):
        d = row._asdict()
        code = str(d.get('代码') or '')
        if code not in codes:
            continue
        seen += 1
        rec = {'last': _num(d.get('最新价')), 'prev': _num(d.get('昨收')),
               'high': _num(d.get('最高')), 'chg': _num(d.get('涨跌幅'))}
        if rec['last'] is not None:
            out[code] = rec
    info = {'source': 'akshare', 'rows': len(df), 'in_universe': seen,
            'valid': len(out), 'outside': max(0, len(df) - seen)}
    return out, info


def _parse_tencent_line(line):
    try:
        if not line.startswith('v_') or '="' not in line:
            return None
        code = line[2:line.index('=')]
        body = line[line.index('="') + 2:].rstrip('";').rstrip('"')
        f = body.split('~')
        if len(f) < 35:
            return None
        rec = {'last': _num(f[3]), 'prev': _num(f[4]),
               'high': _num(f[33]), 'low': _num(f[34]), 'chg': _num(f[32]),
               'amount_wan': _num(f[37]) if len(f) > 37 else None,
               'ceiling': _num(f[47]) if len(f) > 47 else None,
               'floor': _num(f[48]) if len(f) > 48 else None,
               'name': f[1] if len(f) > 1 else '',
               'stamp': f[30] if len(f) > 30 else ''}
        if rec['last'] is None:
            return None
        return code, rec
    except Exception:
        return None


def _tencent_batch(batch, timeout=15):
    url = 'https://qt.gtimg.cn/q=' + ','.join(batch)
    for attempt in range(3):
        try:
            r = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout)
            text = r.read().decode('gbk', errors='ignore')
            out = {}
            for line in text.strip().split('\n'):
                p = _parse_tencent_line(line.strip())
                if p:
                    out[p[0]] = p[1]
            return out
        except Exception:
            time.sleep(0.6 * (attempt + 1))
    return {}


def fetch_tencent(codes, batch_size=400, workers=8, timeout=15):
    """腾讯行情批量快照，零第三方依赖。返回 (data, info)。"""
    codes = list(codes)
    batches = [codes[i:i + batch_size] for i in range(0, len(codes), batch_size)]
    out, failed, stamps, times = {}, 0, {}, {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_tencent_batch, b, timeout): b for b in batches}
        for f in as_completed(futs):
            r = f.result()
            if r:
                out.update(r)
                for c, v in r.items():
                    s = str(v.get('stamp') or '')
                    if len(s) >= 8:
                        stamps[s[:8]] = stamps.get(s[:8], 0) + 1
                    if len(s) >= 14:
                        times[s[8:14]] = times.get(s[8:14], 0) + 1
            else:
                failed += 1
    info = {'source': 'tencent', 'batches': len(batches), 'failed_batches': failed,
            'valid': len(out), 'stamp_date': max(stamps, key=stamps.get) if stamps else None,
            'stamp_votes': stamps,
            'stamp_time': max(times, key=times.get) if times else None,
            'time_votes': times}
    return out, info


def fetch_csv(codes, data_dir, day):
    """本地兜底：data/incoming/YYYY-MM-DD.csv，列 code,last,prev,high,chg（大小写不敏感）。"""
    import csv
    path = os.path.join(data_dir, 'incoming', day + '.csv')
    if not os.path.exists(path):
        return {}, {'source': 'csv', 'valid': 0, 'reason': 'no file'}
    out = {}
    with open(path, encoding='utf-8-sig') as f:
        for row in csv.DictReader(f):
            r = {str(k).strip().lower(): v for k, v in row.items()}
            code = str(r.get('code') or r.get('代码') or '').strip()
            if code not in codes:
                continue
            out[code] = {'last': _num(r.get('last') or r.get('收盘') or r.get('最新价')),
                         'prev': _num(r.get('prev') or r.get('昨收')),
                         'high': _num(r.get('high') or r.get('最高')),
                         'chg': _num(r.get('chg') or r.get('涨跌幅'))}
    return out, {'source': 'csv', 'path': path, 'valid': len(out)}


def probe_date(codes_sample, timeout=8):
    """用腾讯快照的时间戳确认「最新交易日 + 收盘时刻」，防止休市/盘前误写。

    info 里附带 stamp_time（HHMMSS 众数），调用方可用它判断是否已过收盘。
    """
    out, info = fetch_tencent(codes_sample[:20], batch_size=20, workers=1, timeout=timeout)
    if not out:
        return None, info
    d = info.get('stamp_date')
    if d and len(d) == 8:
        return '%s-%s-%s' % (d[:4], d[4:6], d[6:8]), info
    return None, info


def trading_days(start, end, data_dir, timeout=30):
    """优先 akshare 交易日历；失败则周末兜底（再由 probe_date 校验是否真开盘）。"""
    if akshare_available():
        try:
            import akshare as ak
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                df = ak.calendar_trade_date_hist_sina()
            days = [str(x)[:10] for x in df['trade_date'].tolist()]
            out = sorted(d for d in days if start <= d <= end)
            if out or start > end:
                return out, 'akshare_calendar'
        except Exception:
            pass
    import datetime
    out, cur = [], datetime.date.fromisoformat(start)
    stop = datetime.date.fromisoformat(end)
    while cur <= stop:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += datetime.timedelta(days=1)
    return out, 'weekday_fallback'


def fetch(codes, data_dir, day, source='auto', cfg=None):
    """按 source 策略取数，自动降级。返回 (data, info, warnings)。"""
    cfg = cfg or {}
    codes = set(codes)
    warnings, tried = [], []
    order = []
    if source == 'auto':
        order = ['akshare', 'tencent', 'csv']
    elif source == 'westock':
        order = ['westock']
    else:
        order = [source, 'csv'] if source != 'csv' else ['csv']

    result, info = {}, {}
    for s in order:
        try:
            if s == 'akshare':
                if not akshare_available():
                    tried.append('akshare(未安装)')
                    warnings.append('未安装 akshare，已自动改用零依赖的腾讯行情源')
                    continue
                result, info = fetch_akshare(codes)
                tried.append('akshare(ok)')
            elif s == 'tencent':
                result, info = fetch_tencent(
                    sorted(codes),
                    batch_size=int(cfg.get('tencent_batch', 400)),
                    workers=int(cfg.get('tencent_workers', 8)),
                    timeout=int(cfg.get('request_timeout', 120)))
                tried.append('tencent(ok)')
            elif s == 'csv':
                result, info = fetch_csv(codes, data_dir, day)
                tried.append('csv(ok)')
            elif s == 'westock':
                tried.append('westock(已弃用：非公开可安装)')
                continue
            else:
                continue
            if result and len(result) >= len(codes) * 0.85:
                break
            tried[-1] = tried[-1].replace('(ok)', '(覆盖不足:%d)' % len(result))
            warnings.append('%s 覆盖不足（%d/%d），尝试下一个源' %
                            (s, len(result), len(codes)))
        except Exception as ex:
            tried.append('%s(失败:%s)' % (s, type(ex).__name__))
            warnings.append('%s 取数失败：%s' % (s, str(ex)[:120]))

    info = dict(info or {})
    info['tried'] = tried
    info['warnings'] = warnings
    return result, info, warnings
