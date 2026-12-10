"""quotes_hot.json 生成器（L2 快照）——GitHub Actions 交易时段调用。
====================================================================
从本 checkout 的 us_list.json/tw_list.json（main 分支镜像）现算 600 热门池：
  T0 种子   = 两市 bundle 精选 20 只（与 build_mp_release.py US_BUNDLE/TW_BUNDLE 同步维护）
  T1 美股   = 市值降序 330 只
  T2 台股   = 市值 Top150 + 动量 Top50 + 低菜价(veg<30)大市值 Top50
行情源（免费）：
  美股  腾讯 qt.gtimg.cn（GBK 中文乱码不影响数字段）
  台股  TWSE mis.twse.com.tw 官方（海外可达性波动，失败静默保留美股部分）
休市市场跳过；产出 /tmp 下 quotes_hot.json 由 workflow 推孤儿分支 quotes 并 purge jsDelivr。
用法：python scripts/make_quotes_hot.py --out /tmp/quotes_hot.json [--root .]
"""
import argparse
import json
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]  # 数据仓 checkout 根
REPO = 'winston-liuzh/market-auntie-data'
UA = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://mis.twse.com.tw/stock/index.jsp'}

# T0 种子（同步自 build_mp_release.py US_BUNDLE / TW_BUNDLE，勿单边增删）
US_SEED = ['MSFT', 'NVDA', 'AAPL', 'GOOGL', 'AMZN', 'META', 'TSLA', 'SPCX', 'SMCI', 'COST']
TW_SEED = ['2330', '2317', '2454', '2308', '3711', '2882', '2891', '1101', '1216', '6505']

US_BATCH = 60   # 腾讯单请求上限
TW_BATCH = 30   # TWSE 单请求键数上限（tse+otc 双前缀）


def utc_open_us(now: datetime) -> bool:
    """美股 ET 9:30–16:00（夏令时按 3-10 月近似）。"""
    if now.weekday() >= 5:
        return False
    off = 4 if 3 <= now.month <= 10 else 5
    m = now.hour * 60 + now.minute - off * 60
    return 570 <= m <= 960


def utc_open_tw(now: datetime) -> bool:
    """台股台北 9:00–13:30 = UTC 1:00–5:30。"""
    if now.weekday() >= 5:
        return False
    m = now.hour * 60 + now.minute
    return 60 <= m <= 330


def http_get(url: str, timeout: float = 8, headers: dict | None = None) -> str:
    req = urllib.request.Request(url, headers=headers or UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode('utf-8', errors='replace')


def pool_from(root: Path) -> tuple[list[str], list[tuple[str, str]]]:
    """读 main 分支镜像的两市列表 → (美股池, 台股池[(sid, exch)])。"""
    us = json.loads((root / 'us_list.json').read_text(encoding='utf-8'))['rows']
    tw = json.loads((root / 'tw_list.json').read_text(encoding='utf-8'))['rows']
    pool_us = list(US_SEED)
    for r in sorted(us, key=lambda x: -(x.get('mcapYi') or -1)):
        if len(pool_us) >= 350:
            break
        if r['symbol'] not in pool_us:
            pool_us.append(r['symbol'])
    pool_tw = list(TW_SEED)

    def add_tw(rows, n):
        added = 0
        for r in rows:
            if added >= n:
                break
            if r['symbol'] not in pool_tw:
                pool_tw.append(r['symbol'])
                added += 1

    add_tw(sorted(tw, key=lambda x: -(x.get('mcapYi') or -1)), 150)  # 市值 Top150
    add_tw(sorted((x for x in tw if x.get('mom') is not None),
                  key=lambda x: -x['mom']), 50)                      # 动量 Top50
    add_tw(sorted((x for x in tw if x.get('veg') is not None and x['veg'] < 30),
                  key=lambda x: -(x.get('mcapYi') or -1)), 50)       # 低菜价大市值 Top50
    seen, u2, t2 = set(), [], []
    tw_by_sym = {x['symbol']: x for x in tw}
    for s in pool_us:
        if s not in seen:
            seen.add(s)
            u2.append(s)
    for sid in pool_tw:
        if sid in seen or sid not in tw_by_sym:  # 种子里不在当期列表的（2882/2891 金融股未收）跳过
            continue
        seen.add(sid)
        exch = tw_by_sym[sid].get('exch') or 'tse'
        t2.append((sid, exch))
    return u2, t2


def fetch_us(syms: list[str]) -> dict:
    out = {}
    for i in range(0, len(syms), US_BATCH):
        batch = syms[i:i + US_BATCH]
        try:
            body = http_get(f'https://qt.gtimg.cn/q={",".join("us" + s for s in batch)}',
                            headers={'User-Agent': 'Mozilla/5.0',
                                     'Referer': 'https://servicewechat.com/'})
        except Exception as e:
            print(f'US batch {i}: {e}', flush=True)
            continue
        for sym in batch:
            m = re.search(rf'v_us{sym}="([^"]*)"', body)
            if not m:
                continue
            f = m.group(1).split('~')
            try:
                price, prev = float(f[3]), float(f[4])
            except (ValueError, IndexError):
                continue
            if price > 0 and prev > 0:
                out[f'us:{sym}'] = {'p': round(price, 3), 'c': round((price - prev) / prev * 100, 2)}
    return out


def fetch_tw(items: list[tuple[str, str]]) -> dict:
    out = {}
    for i in range(0, len(items), TW_BATCH):
        batch = items[i:i + TW_BATCH]
        ex_ch = '|'.join(f'{e}_{s}.tw' for s, e in batch)
        try:
            body = http_get(f'https://mis.twse.com.tw/stock/api/getStockInfo.jsp'
                            f'?ex_ch={ex_ch}&_={int(datetime.now().timestamp() * 1000)}')
            arr = json.loads(body).get('msgArray') or []
        except Exception as e:
            print(f'TW batch {i}: {e}', flush=True)
            continue
        for it in arr:
            sid = str(it.get('c') or '')
            try:
                y = float(it.get('y'))
                z = float(it.get('z'))
            except (TypeError, ValueError):
                continue
            price = z if z > 0 else y
            if sid and price > 0 and y > 0:
                out[f'tw:{sid}'] = {'p': round(price, 3), 'c': round((price - y) / y * 100, 2)}
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', required=True, help='quotes_hot.json 输出路径')
    ap.add_argument('--root', default=str(ROOT), help='列表数据所在目录（checkout 根）')
    ap.add_argument('--force', action='store_true', help='忽略开市判断（本地验证用）')
    args = ap.parse_args()

    now = datetime.now(timezone.utc)
    us_syms, tw_items = pool_from(Path(args.root))
    print(f'pool: US {len(us_syms)} / TW {len(tw_items)}', flush=True)
    quotes: dict = {}
    if args.force or utc_open_us(now):
        quotes.update(fetch_us(us_syms))
        print(f'US quotes: {sum(1 for k in quotes if k.startswith("us:"))}', flush=True)
    else:
        print('US 休市，跳过', flush=True)
    if args.force or utc_open_tw(now):
        quotes.update(fetch_tw(tw_items))
        print(f'TW quotes: {sum(1 for k in quotes if k.startswith("tw:"))}', flush=True)
    else:
        print('TW 休市，跳过', flush=True)

    if not quotes:
        print('零产出（全休市/全失败）——不覆盖上一份快照', flush=True)
        sys.exit(3)

    Path(args.out).write_text(
        json.dumps({'t': now.strftime('%Y-%m-%dT%H:%MZ'), 'quotes': quotes},
                   ensure_ascii=True, separators=(',', ':')),
        encoding='utf-8')
    print(f'wrote {args.out}: {len(quotes)} 条', flush=True)


if __name__ == '__main__':
    main()
