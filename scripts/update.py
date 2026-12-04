"""ブルックス川 クマ観察ナビ: 公開データを自動で取りに行き data/data.json を更新する。

GitHub Actions から毎日実行される。
- 6/10〜8/5: ADF&G Bristol Bay Daily Salmon Run Summary から Naknek River の日別遡上数
- 11/1〜12/31: NOAA ERSST v5 (ERDDAP) から ベーリング海南東部の9〜10月の水温
- 11/1〜12/31: ADF&G の翌年ブリストル湾ベニザケ予測(PDF)から Naknek River の回帰数
取れなかったときは何も書き換えず終わる(ページは前回の値のまま)。
"""
import datetime as dt
import json
import pathlib
import re
import subprocess
import tempfile
import sys
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "data.json"
SALMON = "https://www.adfg.alaska.gov/index.cfm?adfg=commercialbyareabristolbay.salmon"
ADFG = "https://www.adfg.alaska.gov/index.cfm?adfg=commercialbyareabristolbay.harvestsummary"
ERDDAP = ("https://coastwatch.pfeg.noaa.gov/erddap/griddap/nceiErsstv5.csv?"
          "sst[({y}-09-01):1:({y}-10-01)][(0.0)][(54):1:(60)][(190):1:(200)]")
UA = {"User-Agent": "brooks-bear-navi-updater (GitHub Actions)"}
AK = dt.timezone(dt.timedelta(hours=-9))


def get(url, data=None, timeout=60):
    body = urllib.parse.urlencode(data).encode() if data else None
    req = urllib.request.Request(url, data=body, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def day_index(m, d):
    return {6: d, 7: 30 + d, 8: 61 + d}.get(m, d - 31 if m == 5 else d + 92)


def naknek_for(date):
    """その日の Naknek River の (日別, 累計) 遡上数。載っていなければ None。"""
    html = get(ADFG, {"dateDropdown": date.strftime("%m-%d-%Y")})
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
    m = re.search(r"Naknek River ([\d,]+) ([\d,]+)", text)
    if not m:
        return None
    return int(m.group(1).replace(",", "")), int(m.group(2).replace(",", ""))


def update_season(data, today):
    y = today.year
    start, end = dt.date(y, 6, 10), min(today, dt.date(y, 8, 5))
    if today < start:
        return False
    page = get(ADFG)
    listed = set(re.findall(r'value="(\d\d-\d\d-%d)"' % y, page))
    pts, last_cum = [], None
    d = start
    while d <= end:
        key = d.strftime("%m-%d-%Y")
        if key in listed:
            try:
                r = naknek_for(d)
            except Exception as e:  # 1日分の失敗で全体を止めない
                print("skip", key, e, file=sys.stderr)
                r = None
            if r:
                daily, cum = r
                if daily > 0 or (last_cum is not None and cum > last_cum):
                    pts.append([day_index(d.month, d.day), daily])
                last_cum = cum
        d += dt.timedelta(days=1)
    if len(pts) < 3:
        return False
    total = sum(p[1] for p in pts)
    done = today > dt.date(y, 7, 31)
    data.setdefault("daily", {})[str(y)] = {"pts": pts, "done": done}
    if done:
        set_row(data, y, esc=total)
    print(f"{y}: {len(pts)} days, total {total:,}, done={done}")
    return True


def update_sst(data, today):
    if today.month < 11:
        return False
    y = today.year
    csv = get(ERDDAP.format(y=y))
    vals = {"09": [], "10": []}
    for line in csv.splitlines()[2:]:
        p = line.split(",")
        if len(p) >= 5 and p[4] not in ("", "NaN"):
            vals[p[0][5:7]].append(float(p[4]))
    if not vals["09"] or not vals["10"]:
        return False
    fall = round((sum(vals["09"]) / len(vals["09"]) + sum(vals["10"]) / len(vals["10"])) / 2, 2)
    set_row(data, y + 1, fall=fall)
    print(f"fall SST {y} -> forecast year {y+1}: {fall}")
    return True


def update_fc(data, today):
    """ADF&G の翌年予測のうち Naknek の回帰数（Total, 百万尾）を fc に入れる。すでにあれば触らない。"""
    if today.month < 11:
        return False
    y = today.year + 1
    if str(y) in data.get("fc", {}):
        return False
    page = get(SALMON)
    m = re.search(r'href="([^"]+\.pdf)"[^>]*>\s*%d Bristol Bay Sockeye Salmon Forecast' % y, page)
    if not m:
        print(f"ADF&G {y} forecast not published yet")
        return False
    url = urllib.parse.urljoin(SALMON, m.group(1))
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=120) as r, tempfile.TemporaryDirectory() as td:
        pdf = pathlib.Path(td) / "f.pdf"
        pdf.write_bytes(r.read())
        text = subprocess.run(["pdftotext", "-layout", str(pdf), "-"], capture_output=True, text=True, check=True).stdout
    # 例: "Naknek   1.01  0.66  1.58  0.43  3.67  1.10 ..."（年齢別4つの次が合計）
    m = re.search(r"^\s*Naknek\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)", text, re.M)
    if not m or "Millions of Sockeye" not in text:
        print("Naknek line not found in", url)
        return False
    total = float(m.group(5))
    if not 0.3 <= total <= 30:
        print("Naknek total out of range:", total)
        return False
    data.setdefault("fc", {})[str(y)] = round(total * 1e6)
    data.setdefault("fc_note", {})[str(y)] = "ADF&G公式予測（自動取得）"
    print(f"ADF&G forecast {y}: Naknek {total} million ({url})")
    return True


def set_row(data, y, **kw):
    rows = data["rows"]
    for r in rows:
        if r[0] == y:
            break
    else:
        r = [y, None, None, None, None, None, None, None, None]
        rows.append(r)
        rows.sort(key=lambda x: x[0])
    idx = {"fall": 6, "run": 7, "esc": 8}
    for k, v in kw.items():
        r[idx[k]] = v


def main():
    today = dt.datetime.now(AK).date()
    data = json.loads(DATA.read_text(encoding="utf-8"))
    changed = False
    for fn in (update_season, update_sst, update_fc):
        try:
            changed |= fn(data, today)
        except Exception as e:
            print(fn.__name__, "failed:", e, file=sys.stderr)
    if changed:
        data["updated"] = today.isoformat()
        DATA.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print("changed" if changed else "no change")


if __name__ == "__main__":
    main()
