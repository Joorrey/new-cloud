#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日盘后生成 data/ext_fund.json：资金流重点票池当日分档净额增量。

与内嵌扩展库 F[code] 完全同字段、同单位（元）：
  [date, 主力净, 超大单, 大单, 中单, 小单, 主力流入, 主力流出, 收盘价]
前端表格只展示前 5 档净额 + 收盘价；「主力流入/流出」公开源无对应字段，填 0。

分档资金流没有浏览器可直连的公开 CORS 接口，故由本脚本在 GitHub Actions
收盘后生成文件，前端 ext.html 自动从同源 data/ 或已配置的 Pages 地址拉取：
  · 源1 westock fund flow（本机装有 CLI 时优先，字段最全）
  · 源2 东方财富 ulist 批量净额接口（零依赖，Actions 境外主机通常可达）
  · 收盘价用腾讯批量快照 last 兜底
收盘闸门、幂等、原子写入、全源失败静默跳过（不写空值），与 update_ext.py 同款。

用法：python update_fund.py [--force]
"""
import os, sys, json, argparse, datetime, shutil, subprocess, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, 'data')
sys.path.insert(0, HERE)
import data_source as DS  # noqa: E402

CFG = os.path.join(HERE, 'config.json')
EXT = os.path.join(DATA, 'ext_fund.json')
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
      'Referer': 'https://quote.eastmoney.com/'}


def log(m):
    print('[%s] %s' % (datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), m), flush=True)


def atomic(path, obj):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, path)


def secid(code):
    if code.startswith('sh'):
        return '1.' + code[2:]
    return '0.' + code[2:]


def http_json(url, timeout=12):
    r = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout)
    return json.loads(r.read().decode('utf-8', 'ignore'))


def eastmoney(codes, day):
    """东方财富 ulist 批量分档净额：f62 主力 / f66 超大 / f72 大 / f78 中 / f84 小 / f2 收盘。"""
    out, failed = {}, 0
    B = 50
    for i in range(0, len(codes), B):
        b = codes[i:i + B]
        url = ('https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2&'
               'fields=f12,f2,f62,f66,f72,f78,f84&secids=' + ','.join(secid(c) for c in b))
        try:
            j = http_json(url)
            diff = ((j or {}).get('data') or {}).get('diff') or []
            for e in diff:
                c6 = str(e.get('f12') or '')
                hit = next((c for c in b if c[2:] == c6), None)
                if not hit:
                    continue
                num = lambda k: int(float(e.get(k) or 0))
                out[hit] = [day, num('f62'), num('f66'), num('f72'), num('f78'), num('f84'),
                            0, 0, float(e.get('f2') or 0)]
        except Exception as ex:
            failed += 1
            if failed <= 2:
                log('东方财富批次失败 %d/%d：%s' % (i // B + 1, (len(codes) + B - 1) // B, ex))
    return out, failed


def westock_cli(codes, day):
    """本机装有 westock CLI 时用它（字段最全，含主力流入/流出）。"""
    exe = shutil.which('westock')
    if not exe:
        return {}, -1
    out = {}
    F = ['MainNetFlow', 'JumboNetFlow', 'BlockNetFlow', 'MidNetFlow',
         'SmallNetFlow', 'MainInFlow', 'MainOutFlow', 'ClosePrice']
    try:
        for i in range(0, len(codes), 20):
            b = codes[i:i + 20]
            r = subprocess.run([exe, 'fund', 'flow', ','.join(b), '--start', day,
                                '--end', day, '--raw'], capture_output=True, text=True, timeout=90)
            if r.returncode != 0:
                continue
            j = json.loads(r.stdout or '{}')
            for e in ((j or {}).get('data') or []):
                c = ((e or {}).get('data') or {}).get('code')
                if c not in b:
                    continue
                for x in (((e or {}).get('data') or {}).get('data') or []):
                    if (x.get('date') or x.get('EndDate')) != day:
                        continue
                    out[c] = [day] + [int(float(x.get(f) or 0)) for f in F]
    except Exception as ex:
        log('westock CLI 源失败：%s' % ex)
    return out, 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--force', action='store_true', help='重拉并覆盖当日')
    a = ap.parse_args()
    cfg = json.load(open(CFG, encoding='utf-8'))
    ext = json.load(open(EXT, encoding='utf-8'))
    codes = ext.get('codes') or []
    if not codes:
        log('跳过：ext_fund.json 无资金流重点票池 codes')
        return {'ok': False, 'reason': 'NO_CODES'}

    # 1) 收盘闸门（与 update_ext.py 完全同款）
    day, pinfo = DS.probe_date(codes[:20])
    stime = str(pinfo.get('stamp_time') or '')
    close_after = str(cfg.get('close_after') or '150000').strip()
    if not day:
        log('跳过：无法确认行情日期')
        return {'ok': False, 'reason': 'NO_DATE'}
    if stime and len(stime) == 6 and stime < close_after:
        log('跳过：行情时间戳 %s 早于收盘时刻 %s（未收盘不写入）' % (stime, close_after))
        return {'ok': False, 'reason': 'NOT_CLOSED'}
    if day < ext['end'] or (day == ext['end'] and not a.force):
        log('资金流数据已是最新（%s）' % ext['end'])
        return {'ok': True, 'reason': 'ALREADY_LATEST', 'day': ext['end']}

    # 2) 多源取数
    rows, src, wfail = westock_cli(codes, day)
    if len(rows) >= len(codes) * 0.5:
        src = 'westock fund flow（本机 CLI）'
    else:
        rows, failed = eastmoney(codes, day)
        src = '东方财富 ulist 分档净额（公开源）'
        if len(rows) < len(codes) * 0.5:
            log('跳过：资金流覆盖不足 %d/%d（失败批次 %d），不写脏数据' % (len(rows), len(codes), failed))
            return {'ok': False, 'reason': 'COVERAGE_TOO_LOW'}

    # 3) 收盘价兜底（腾讯批量快照，与前端主源同源）
    miss = [c for c, r in rows.items() if not r[8]]
    if miss:
        try:
            snap, info = DS.fetch_tencent(miss, batch_size=400, workers=8, timeout=120)
            for c, r in snap.items():
                if c in rows and r.get('last'):
                    rows[c][8] = float(r['last'])
            log('收盘价兜底 %d/%d 只' % (len(snap), len(miss)))
        except Exception as ex:
            log('收盘价兜底失败：%s' % ex)

    ext.update({'end': day, 'generated': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
                'source': src, 'rows': rows})
    atomic(EXT, ext)
    log('完成：%s 资金流 %d/%d 只（%s）；前端明细快照日期将同步至 %s'
        % (day, len(rows), len(codes), src, day))
    return {'ok': True, 'day': day, 'stocks': len(rows), 'source': src}


if __name__ == '__main__':
    r = main()
    print(json.dumps(r, ensure_ascii=False))
    sys.exit(0 if r.get('ok') else 0)   # 跳过不视为 workflow 失败
