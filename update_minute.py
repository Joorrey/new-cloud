#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日盘后生成 data/ext_minute.json：921 只重点票的「近 5 个交易日」分时衍生指标。

用腾讯 5 分钟 K 线公开接口（CORS *，零第三方依赖）：
  https://ifzq.gtimg.cn/appstock/app/kline/mkline?param=<code>,m5,,320
每根 [YYYYMMDDHHMM, 开, 收, 高, 低, 成交量(手), {}, 换手]，约 320 根 ≈ 最近 7 个交易日。
按交易日分组、跳过不完整日（<40 根），取最近 5 日，计算与内嵌 minute_feat 同名字段：
  open / high / low / close / vwap / amp / close_pos / tail_ratio / bars

口径差异（已在前端标注）：内嵌历史由逐分钟序列精算（bars≈267），本脚本为 5 分钟
K 线近似（bars=48，granularity=m5）；VWAP 用 5 分钟典型价成交量加权，尾盘占比用
最后 6 根（30 分钟）成交量代理成交额，趋势一致、数值有小幅差异。

收盘闸门、幂等、原子写、覆盖不足跳过，与 update_ext.py / update_fund.py 同款。
用法：python update_minute.py [--force]
"""
import os, sys, json, argparse, datetime, urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, 'data')
sys.path.insert(0, HERE)
import data_source as DS  # noqa: E402

CFG = os.path.join(HERE, 'config.json')
OUT = os.path.join(DATA, 'ext_minute.json')
FUNDF = os.path.join(DATA, 'ext_fund.json')
URL = 'https://ifzq.gtimg.cn/appstock/app/kline/mkline?param=%s,m5,,320'
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
      'Referer': 'https://gu.qq.com/'}
WORKERS = 16


def log(m):
    print('[%s] %s' % (datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), m), flush=True)


def atomic(path, obj):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, path)


def fetch(code):
    try:
        r = urllib.request.urlopen(urllib.request.Request(URL % code, headers=UA), timeout=12)
        j = json.loads(r.read().decode('utf-8', 'ignore'))
        if j.get('code') != 0:
            return None
        a = ((j.get('data') or {}).get(code) or {}).get('m5') or []
        return a or None
    except Exception:
        return None


def feat(bars):
    """一组同一交易日的 m5 K线 → 与内嵌 minute_feat 同名字段。"""
    try:
        op = float(bars[0][1])
        cl = float(bars[-1][2])
        hi = max(float(x[3]) for x in bars)
        lo = min(float(x[4]) for x in bars)
        vols = [float(x[5]) for x in bars]
        tv = sum(vols)
        vwap = sum(((float(x[2]) + float(x[3]) + float(x[4])) / 3) * v for x, v in zip(bars, vols)) / max(1, tv)
        tail = sum(vols[-6:]) / max(1, tv)        # 最后 6 根 = 30 分钟
        return {'open': op, 'high': hi, 'low': lo, 'close': cl,
                'vwap': round(vwap, 3), 'amp': round((hi - lo) / op * 100, 2) if op else 0,
                'close_pos': round((cl - lo) / max(0.001, hi - lo), 3),
                'tail_ratio': round(tail, 3), 'bars': len(bars), 'granularity': 'm5'}
    except Exception:
        return None


def feats_for(code, bars):
    groups = {}
    for x in bars:
        if not x or not x[0] or len(x[0]) < 8:
            continue
        groups.setdefault(x[0][:8], []).append(x)
    days = sorted(k for k, g in groups.items() if len(g) >= 40)[-1:]   # 只输出最新完整交易日，滚动窗口由前端负责
    out = {}
    for d in days:
        f = feat(groups[d])
        if f:
            out[d] = f
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--force', action='store_true', help='重拉并覆盖当日')
    a = ap.parse_args()
    cfg = json.load(open(CFG, encoding='utf-8'))
    fund = json.load(open(FUNDF, encoding='utf-8'))
    codes = fund.get('codes') or []
    if not codes:
        log('跳过：ext_fund.json 无资金流/分时重点票池 codes')
        return {'ok': False, 'reason': 'NO_CODES'}
    cur = json.load(open(OUT, encoding='utf-8')) if os.path.exists(OUT) else {'end': '', 'feats': {}}

    # 1) 收盘闸门
    day, pinfo = DS.probe_date(codes[:20])
    stime = str(pinfo.get('stamp_time') or '')
    close_after = str(cfg.get('close_after') or '150000').strip()
    if not day:
        log('跳过：无法确认行情日期')
        return {'ok': False, 'reason': 'NO_DATE'}
    if stime and len(stime) == 6 and stime < close_after:
        log('跳过：行情时间戳 %s 早于收盘时刻 %s（未收盘不写入）' % (stime, close_after))
        return {'ok': False, 'reason': 'NOT_CLOSED'}
    if day < cur['end'] or (day == cur['end'] and not a.force):
        log('分时指标已是最新（%s，近5个交易日）' % cur['end'])
        return {'ok': True, 'reason': 'ALREADY_LATEST', 'day': cur['end']}

    # 2) 并发拉 5 分钟 K 线
    feats, done = {}, 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(fetch, c): c for c in codes}
        for fu in as_completed(futs):
            c = futs[fu]
            bars = fu.result()
            if bars:
                f = feats_for(c, bars)
                if f:
                    feats[c] = f
                    done += 1
    if done < len(codes) * 0.5:
        log('跳过：分时覆盖不足 %d/%d，不写脏数据' % (done, len(codes)))
        return {'ok': False, 'reason': 'COVERAGE_TOO_LOW'}
    # 末日必须包含收盘当日，否则视为未定稿
    key = day.replace('-', '')
    has_day = sum(1 for c in feats if key in feats[c])
    if has_day < done * 0.6:
        log('跳过：%s 分时数据覆盖率 %d/%d 不足，疑似未定稿' % (day, has_day, done))
        return {'ok': False, 'reason': 'NOT_FINAL'}
    feats = {c: f for c, f in feats.items() if key in f}   # 只保留当日增量，避免停牌票旧日混入
    done = len(feats)

    obj = {'end': day, 'generated': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
           'source': '腾讯 5 分钟 K 线（ifzq.gtimg.cn，公开源）',
           'granularity': 'm5', 'unit': '价格元；amp/close_pos/tail_ratio 见前端口径说明',
           'codes': codes, 'feats': feats}
    atomic(OUT, obj)
    log('完成：%s 分时衍生指标 %d/%d 只（当日增量）；前端将滚动保留近5个交易日'
        % (day, done, len(codes)))
    return {'ok': True, 'day': day, 'stocks': done}


if __name__ == '__main__':
    r = main()
    print(json.dumps(r, ensure_ascii=False))
    sys.exit(0 if r.get('ok') else 0)   # 跳过不视为 workflow 失败
