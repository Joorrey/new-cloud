#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""九门复盘联网版 · 每日增量更新引擎（公开数据源版）。

每日收盘后：确认交易日 → 拉全市场快照 → 按同一口径判定收盘涨停
→ 重算连板段/当日梯队/共振索引 → 刷新收盘价与市值 → 原子写回。

数据源：akshare 新浪全市场快照（主）→ 腾讯行情批量（备，零安装）→ 本地 CSV（兜底）。
不再依赖本机 westock 命令行。
"""
import json, os, sys, time, subprocess, datetime, argparse
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, 'data')
CONFIG = os.path.join(HERE, 'config.json')
CORE = os.path.join(DATA, 'core_data.json')
STATUS = os.path.join(DATA, 'status.json')
LOG = os.path.join(DATA, 'update.log')
LOCK = os.path.join(DATA, 'update.lock')
sys.path.insert(0, HERE)
import data_source as DS  # noqa: E402


def log(msg):
    line = '[%s] %s' % (datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), msg)
    print(line, flush=True)
    try:
        with open(LOG, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def load_cfg():
    return json.load(open(CONFIG, encoding='utf-8'))


def limit_rates(code):
    if code.startswith('bj'):
        return [0.30, 0.20, 0.10, 0.05]
    if code.startswith('sh688') or code.startswith('sz30'):
        return [0.20, 0.10, 0.05]
    return [0.10, 0.05]


def is_zt(prev, last, high, chg, rates, ceiling=None):
    """与历史回测（2026-12-14 补齐版）一致的收盘封板判定；官方涨停价优先。

    2026-12-28 校准：ST能特 sz002102 收 2.29、最高 2.30、涨幅 5.05%，
    旧口径按 prev*1.05=2.29 命中「5cm 理论价」误判涨停，而行情源官方
    涨停价 f[47] 实为 2.40（10cm），当日并未涨停。有官方价时严格按
    官方价 + 半分钱容差判定，不再遍历理论档位。
    """
    if last is None or high is None:
        return False
    if ceiling is not None and ceiling > 0:
        return abs(last - ceiling) <= 0.005 and abs(last - high) <= 0.005
    if abs(last - high) > 0.011:
        return False
    if prev and prev > 0:
        for r in rates:
            if abs(last - round(prev * (1 + r), 2)) <= 0.011:
                return True
    if chg is None:
        return False
    for r in rates:
        # 与 2026-12-14 补齐后的历史口径一致：仅 10/20/30cm 档放宽涨幅兜底，
        # 覆盖行情源复权价导致涨幅略偏离 10.00%/20.00% 的一字板；5cm 档不做兜底防误判。
        if r < 0.10:
            continue
        if (r * 100 - 0.5) <= chg <= (r * 100 * 1.2 + 0.5):
            return True
    return False


def rebuild_segments(zt, td_index):
    segs = {}
    for code, ds in zt.items():
        cur, out = [], []
        for d in ds:
            i = td_index.get(d)
            if i is None:
                continue
            if cur and i == td_index[cur[-1]] + 1:
                cur.append(d)
            else:
                if cur:
                    out.append(cur)
                cur = [d]
        if cur:
            out.append(cur)
        segs[code] = [{'start': s[0], 'end': s[-1], 'n': len(s), 'days': s} for s in out]
    return segs


def atomic_json(path, obj):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, path)


def read_status():
    try:
        return json.load(open(STATUS, encoding='utf-8'))
    except Exception:
        return {'history': []}


def write_status(st):
    atomic_json(STATUS, st)


def next_tick(cfg, now=None):
    # Actions runner 为 UTC；更新时刻按 config 的北京时间语义显示，避免「下次更新 15:05」
    # 被误解为 UTC 15:05（北京 23:05）。
    now = now or (datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
                  .replace(tzinfo=None))
    hh, mm = [int(x) for x in cfg['update_time'].split(':')]
    t = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if t <= now:
        t += datetime.timedelta(days=1)
    return t


def source_label(info):
    s = info.get('source', '?')
    return {'akshare': 'akshare·新浪全市场', 'tencent': '腾讯行情·批量快照',
            'csv': '本地 CSV', 'westock': 'westock CLI'}.get(s, s)


def do_update(cfg, force=False, full=False):
    if os.path.exists(LOCK):
        age = time.time() - os.path.getmtime(LOCK)
        if age < 3600:
            return {'ok': False, 'reason': 'already_running', 'msg': '已有更新任务在运行'}
        os.remove(LOCK)
    with open(LOCK, 'w') as f:
        f.write(str(os.getpid()))

    st = read_status()
    st['updating'] = True
    st['last_result'] = '正在更新…'
    write_status(st)
    t0 = time.time()
    try:
        core = json.load(open(CORE, encoding='utf-8'))
        zt, daily = core['zt'], core['daily']
        td = core['trading_days']
        univ = core['universe']
        last_price = core.get('last_price', {})
        codes = sorted(univ)
        last = td[-1]
        today = datetime.date.today().isoformat()
        source = cfg.get('source', 'auto')

        # 1) 确认待补交易日
        start = last if force else (
            datetime.date.fromisoformat(last) + datetime.timedelta(days=1)).isoformat()
        cand, cal_src = DS.trading_days(start, today, DATA)
        cand = [d for d in cand if (d > last or (force and d == last)) and d <= today]
        log('数据源策略=%s｜交易日历=%s｜待补交易日 %d 天：%s' %
            (source, cal_src, len(cand), ','.join(cand) or '无'))

        result = {'ok': True, 'new_days': [], 'added_zt': 0, 'data_end': last,
                  'msg': '', 'warnings': [],
                  'source': 'akshare·新浪全市场' if DS.akshare_available() else '腾讯行情·批量快照'}

        if last >= today and not force:
            result['msg'] = '数据已是最新（%s）' % last
        elif not cand:
            result['msg'] = '今日无新增交易日（休市或已收盘同步）'
        else:
            # 2) 用腾讯时间戳确认「最新交易日」，防止休市/盘前把旧数据写成新的一天
            probe_day, probe_info = DS.probe_date(codes)
            log('行情日期探针：%s（腾讯时间戳 %s）' %
                (probe_day or '无法确认', probe_info.get('stamp_date') or '—'))
            st['probe_date'] = probe_day
            if not probe_day:
                raise RuntimeError('NETWORK_OR_NOT_CLOSED')
            # 2b) 收盘时刻校验：定时任务提前到 15:00 后，日期探针只认「哪一天」，
            #     拦不住「当天盘前/盘中」。用行情时间戳的时分秒众数确认已过收盘，
            #     否则会把盘中价当成收盘价写入，涨停判定就全错了。
            close_after = str(cfg.get('close_after') or '150000').strip()
            stamp_time = str(probe_info.get('stamp_time') or '')
            st['stamp_time'] = stamp_time or None
            log('行情时刻探针：%s（要求 ≥ %s）' %
                (stamp_time or '无法确认', close_after))
            day = cand[-1] if not force else cand[0]
            if force and day < probe_day:
                day = probe_day
            if probe_day != day:
                result['msg'] = ('行情最新交易日为 %s，与待补日 %s 不一致（休市或未收盘），本次跳过，不写入数据' %
                                 (probe_day, day))
                result['warnings'].append(result['msg'])
                log(result['msg'])
                cand = []
            elif stamp_time and len(stamp_time) == 6 and stamp_time < close_after:
                result['msg'] = ('行情时间戳 %s:%s:%s 早于收盘时刻 %s:%s（A股 15:00 收盘），'
                                 '本次跳过、不写入数据；收盘后的定时任务会自动补上' %
                                 (stamp_time[:2], stamp_time[2:4], stamp_time[4:],
                                  close_after[:2], close_after[2:4]))
                result['warnings'].append(result['msg'])
                log(result['msg'])
                cand = []
            elif len(cand) > 1:
                missed = cand[:-1]
                result['warnings'].append(
                    '缺席 %d 个交易日（%s…%s）：实时快照接口只能补最新一日；如需补齐请运行 python backfill.py' %
                    (len(missed), missed[0], missed[-1]))
                log(result['warnings'][-1])
                cand = [cand[-1]]

            for day in cand:
                # 3) 取数（自动降级）
                bars, info, warnings = DS.fetch(codes, DATA, day, source=source, cfg=cfg)
                result['warnings'].extend(warnings)
                if not bars:
                    raise RuntimeError('EMPTY_DATA')
                used = source_label(info)
                result['source'] = used
                log('取数完成：%s｜有效 %d/%d 只｜批次/日历 %s｜链路 %s' %
                    (used, len(bars), len(codes),
                     json.dumps({k: info.get(k) for k in ['rows', 'batches', 'failed_batches',
                                                          'outside', 'stamp_date'] if info.get(k) is not None},
                                ensure_ascii=False), ' → '.join(info.get('tried', []))))
                for w in warnings:
                    log('  ! ' + w)

                # 3.5) 官方涨停价补齐：akshare / CSV 主源不含 f[47]，
                #       用一次腾讯批量快照补 ceiling（约 14 批、1 秒内），
                #       避免按理论 5cm/10cm 档位猜测造成 ST 票误判。
                n_noceil = sum(1 for c, r in bars.items() if r.get('ceiling') is None)
                if n_noceil > len(bars) * 0.5:
                    try:
                        ceil_bars, _ = DS.fetch_tencent(codes, batch_size=400, workers=8)
                        for c, r in ceil_bars.items():
                            if c in bars and r.get('ceiling') is not None:
                                bars[c]['ceiling'] = r['ceiling']
                        log('官方涨停价补齐：%d/%d 只（腾讯 f[47]）' %
                            (sum(1 for r in bars.values() if r.get('ceiling') is not None), len(bars)))
                    except Exception as e:
                        log('官方涨停价补齐失败，回退理论价：%s' % e)

                # 4) 判定涨停 + 刷新收盘价
                hit, covered = [], 0
                for c, rec in bars.items():
                    if c not in zt:
                        continue
                    covered += 1
                    if rec.get('last') is not None:
                        last_price[c] = rec['last']
                    if is_zt(rec.get('prev'), rec.get('last'), rec.get('high'),
                             rec.get('chg'), limit_rates(c), rec.get('ceiling')):
                        hit.append(c)
                hit = sorted(set(hit))
                if covered < len(codes) * 0.85:
                    raise RuntimeError('COVERAGE_TOO_LOW:%d/%d' % (covered, len(codes)))
                for c, ds in zt.items():
                    if day in ds:
                        ds.remove(day)
                for c in hit:
                    zt.setdefault(c, []).append(day)
                zt = {k: sorted(v) for k, v in zt.items()}
                daily[day] = hit
                if day not in td:
                    td.append(day)
                result['added_zt'] += len(hit)
                log('%s：判定收盘涨停 %d 家，收盘价覆盖 %d/%d 只' %
                    (day, len(hit), len(last_price), len(codes)))

            td = sorted(set(td))
            td_index = {d: i for i, d in enumerate(td)}
            core['trading_days'] = td
            # meta.end 与交易日历同步（旧版一直停在 2026-12-15，前端/日志的「数据截止」会误显示旧日）
            try: core['meta']['end'] = td[-1]
            except Exception: pass
            core['zt'] = zt
            core['daily'] = {d: sorted(v) for d, v in sorted(daily.items())}
            core['segments'] = rebuild_segments(zt, td_index)
            core['rank'] = sorted(zt, key=lambda c: (-len(zt[c]), c))
            core['last_price'] = last_price
            atomic_json(CORE, core)
            result['data_end'] = td[-1]
            result['new_days'] = cand
            if not result['msg']:
                result['msg'] = '已补 %d 个交易日，新增 %d 个涨停样本（数据源：%s）' % (
                    len(cand), result['added_zt'], used)

        # 5) 低频重算七板梯队（默认每 7 天）
        last_bd = st.get('board7_end') or '1970-01-01'
        age = (datetime.date.today() - datetime.date.fromisoformat(last_bd)).days
        if full or age >= cfg.get('board7_refresh_days', 7):
            try:
                from rebuild_board7 import rebuild
                n = rebuild(DATA)
                st['board7_end'] = datetime.date.today().isoformat()
                log('七板梯队已重算：%d 只龙头' % n)
                result['board7_rebuilt'] = True
            except Exception as ex:
                log('七板梯队重算失败（沿用快照）：%s' % str(ex)[:120])

        result['elapsed'] = round(time.time() - t0, 1)
        st.update({
            'mode': 'live', 'data_end': result['data_end'], 'end': result['data_end'],
            'zt_days_total': sum(len(v) for v in json.load(open(CORE, encoding='utf-8'))['zt'].values()),
            'last_update': datetime.datetime.now().isoformat(timespec='seconds'),
            'last_result': result['msg'], 'updating': False,
            'data_source': result.get('source', '—'),
            'probe_date': st.get('probe_date'),
            'next_update': next_tick(cfg).isoformat(timespec='seconds'),
        })
        hist = st.get('history') or []
        hist.insert(0, {'time': st['last_update'], 'result': result['msg'],
                        'source': result.get('source', '—'),
                        'days': result.get('new_days', []), 'elapsed': result['elapsed']})
        st['history'] = hist[:30]
        write_status(st)
        log('更新完成：%s，耗时 %ss' % (result['msg'], result['elapsed']))
        return result
    except Exception as ex:
        reason = str(ex)[:200]
        hints = {
            'NETWORK_OR_NOT_CLOSED': '无法连接行情源或当日未收盘，已跳过写入；请检查网络或在 15:00 后重试',
            'EMPTY_DATA': '所有数据源均未返回数据；检查网络，或把当日 CSV 放到 data/incoming/',
            'COVERAGE_TOO_LOW': '行情覆盖不足，为保护历史数据本次不写入',
        }
        msg = hints.get(reason.split(':')[0], '更新失败：' + reason)
        log(msg)
        st = read_status()
        st.update({'updating': False, 'last_result': msg,
                   'next_update': next_tick(cfg).isoformat(timespec='seconds')})
        write_status(st)
        return {'ok': False, 'reason': reason, 'msg': msg}
    finally:
        try:
            os.remove(LOCK)
        except Exception:
            pass


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--full', action='store_true', help='强制重算七板梯队')
    ap.add_argument('--force', action='store_true', help='重拉最新交易日（刷新收盘价）')
    a = ap.parse_args()
    cfg = load_cfg()
    r = do_update(cfg, force=a.force, full=a.full)
    print(json.dumps(r, ensure_ascii=False))
    sys.exit(0 if r.get('ok') else 1)
