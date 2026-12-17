#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日盘后生成 data/ext_fund.json：资金流重点票池当日分档净额增量。

与内嵌扩展库 F[code] 完全同字段、同单位（元）、**同口径（westock fund flow）**：
  [date, 主力净, 超大单, 大单, 中单, 小单, 主力流入, 主力流出, 收盘价]

【口径硬约束】只有 westock fund flow 与内嵌 5 档净额同口径。实测东方财富
ulist 在本环境 502/403、新浪 qsfx_zjlrqs 虽可达但 netamount/r0_net 与
westock MainNetFlow 数值与符号都不一致，不能混入同一张表。因此本脚本
**默认只接受同口径源**，找不到就明确跳过并打印原因，绝不写异口径或空值。

同口径源查找顺序：
  1. 仓库内 bin/westock（静态 x86-64 Linux ELF，Actions ubuntu-latest 可直接执行）
  2. 系统 PATH 中的 westock（本机 / 沙盒）
  3. 都没有 → 跳过，日志给出解决指引

收盘闸门、幂等、原子写入、覆盖不足跳过，与 update_ext.py 同款。
前端 ext.html 自动从同源 data/ 或已配置 Pages 地址拉取本文件并校验 source。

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


def westock_exe():
    """优先用仓库内 bin/westock（Actions 可执行），否则用系统 PATH。"""
    p = os.path.join(HERE, 'bin', 'westock')
    if os.path.isfile(p):
        try:
            os.chmod(p, 0o755)
        except Exception:
            pass
        return p
    return shutil.which('westock')


def westock_cli(codes, day):
    """唯一同口径源：westock fund flow（含 5 档净额 + 主力流入/流出 + 收盘价）。"""
    exe = westock_exe()
    if not exe:
        return {}, -1
    out = {}
    F = ['MainNetFlow', 'JumboNetFlow', 'BlockNetFlow', 'MidNetFlow',
         'SmallNetFlow', 'MainInFlow', 'MainOutFlow', 'ClosePrice']
    bs = [codes[i:i + 20] for i in range(0, len(codes), 20)]

    def one(b):
        try:
            r = subprocess.run([exe, 'fund', 'flow', ','.join(b), '--start', day,
                                '--end', day, '--raw'], capture_output=True, text=True, timeout=90)
            if r.returncode != 0:
                return {}
            j = json.loads(r.stdout or '{}')
            o = {}
            for e in ((j or {}).get('data') or []):
                c = ((e or {}).get('data') or {}).get('code')
                if c not in b:
                    continue
                for x in (((e or {}).get('data') or {}).get('data') or []):
                    if (x.get('date') or x.get('EndDate')) != day:
                        continue
                    o[c] = [day] + [int(float(x.get(f) or 0)) for f in F[:-1]] + [round(float(x.get('ClosePrice') or 0), 2)]
            return o
        except Exception:
            return {}
    try:
        with __import__('concurrent.futures', fromlist=['ThreadPoolExecutor']).ThreadPoolExecutor(max_workers=8) as ex:
            for r in ex.map(one, bs):
                out.update(r)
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
    if day == ext['end'] and not a.force:
        # 同日精度自检：旧脚本把 westock 的 ClosePrice 整数化（9.48→9），
        # 这里用腾讯收盘快照直接校准已落盘的同日行，不必重拉 920 只 westock 明细。
        try:
            snap, info = DS.fetch_tencent(list(ext['rows'].keys()), batch_size=400, workers=8, timeout=120)
            fixed = 0
            for c, r in snap.items():
                row = ext['rows'].get(c)
                if row and r.get('last') and abs(float(row[8] or 0) - float(r['last'])) > 0.005:
                    row[8] = float(r['last'])
                    fixed += 1
            if fixed:
                ext['generated'] = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
                atomic(EXT, ext)
                log('已校准同日收盘价 %d/%d 只（腾讯收盘快照，两位小数）；generated 已更新，前端会自动重刷该日明细'
                    % (fixed, len(ext['rows'])))
            else:
                log('资金流数据已是最新（%s）；收盘价精度自检通过（%d 只）' % (ext['end'], len(ext['rows'])))
        except Exception as ex:
            log('资金流数据已是最新（%s）；收盘价精度自检失败：%s' % (ext['end'], ex))
        return {'ok': True, 'reason': 'ALREADY_LATEST', 'day': ext['end'], 'calibrated': True}
    if day < ext['end']:
        log('资金流数据已是最新（%s）' % ext['end'])
        return {'ok': True, 'reason': 'ALREADY_LATEST', 'day': ext['end']}
    log('资金流增量落后：ext_fund.json 停在 %s，行情已到 %s' % (ext['end'], day))

    # 2) 只取同口径源；异口径（东财/新浪）数值与内嵌 MainNetFlow 不同，禁止混入
    rows, _ = westock_cli(codes, day)
    if not rows:
        log('跳过：未找到同口径 westock 源（仓库 bin/westock 或系统 PATH 均无）。'
            '东方财富/新浪为异口径，为保持历史一致性不写入。'
            '解决：把 westock 静态二进制放到仓库 bin/ 目录，或本地生成 ext_fund.json 后上传。')
        return {'ok': False, 'reason': 'NO_SAME_CALIBER_SOURCE'}
    if len(rows) < len(codes) * 0.5:
        log('跳过：同口径资金流覆盖不足 %d/%d，不写脏数据' % (len(rows), len(codes)))
        return {'ok': False, 'reason': 'COVERAGE_TOO_LOW'}
    src = 'westock fund flow（同口径）'

    # 3) 收盘价兜底（腾讯批量快照，与前端主源同源）
    # 收盘价一律以腾讯收盘快照校准（westock 的 ClosePrice 会被整数化，如 9.48→9）
    try:
        snap, info = DS.fetch_tencent(list(rows.keys()), batch_size=400, workers=8, timeout=120)
        n = 0
        for c, r in snap.items():
            if c in rows and r.get('last'):
                rows[c][8] = float(r['last']); n += 1
        log('收盘价校准 %d/%d 只（腾讯收盘快照）' % (n, len(rows)))
    except Exception as ex:
        log('收盘价校准失败：%s' % ex)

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
