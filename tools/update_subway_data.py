#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
부산 도시철도 역·시간표 데이터 갱신 도구

앱이 쓰는 지하철 데이터 3개를 공공데이터로 다시 만든다.
  app/src/main/assets/subway_stations.tsv   역 목록 (이름 5개 언어 + 좌표 + 환승 묶음)
  app/src/main/assets/subway_timetable.txt  역별 열차 시간표 (평일/토요일/휴일 × 방향)
  app/src/main/assets/subway_holidays.txt   공휴일 (휴일 시간표를 쓰는 날)

원천
  - 시간표 1~4호선: 부산교통공사_부산도시철도 열차시각표 조회 서비스_GW (B551542/trainTime/getTrainTime)
      역 하나를 부르면 평일·토·휴일 × 양방향이 한꺼번에 온다 (day·updown 파라미터는 무시됨).
      자정 넘은 열차는 '24:35:40' 처럼 24시 이후로 표기된다.
  - 시간표 동해선·부산김해경전철: 국토교통부_(TAGO)_지하철정보 (GetSubwaySttnAcctoSchdulList)
      토요일(02)이 비어 있으면 주말 시간표(03)를 토요일에도 쓴다 (둘 다 평일/주말 두 가지).
  - 공휴일: 한국천문연구원_특일 정보 (getRestDeInfo) — 올해·내년
  - 역 이름·좌표: tools/subway_raw/ 의 공공데이터 파일 (README 참고)

서비스 키는 ApiClient.kt 의 API_KEY 를 읽어 쓴다 (화면에 출력하지 않음). 환경변수 SUBWAY_SERVICE_KEY 로 바꿀 수 있다.

사용법
  python tools/update_subway_data.py            # 받기 → 요약 → 적용할지 묻기 (적용 전 백업)
  python tools/update_subway_data.py --apply    # 묻지 않고 적용
  python tools/update_subway_data.py --stage    # 만들기만 (tools/_generated/)
  python tools/update_subway_data.py --stations-only   # 시간표는 받지 않고 역 목록만 (API 호출 없음)
"""
import argparse
import csv
import datetime
import html
import io
import json
import math
import os
import re
import shutil
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from collections import Counter, defaultdict

TOOLS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TOOLS)
RAW = os.path.join(TOOLS, "subway_raw")
GEN = os.path.join(TOOLS, "_generated")
BACKUP = os.path.join(TOOLS, "_backup")
ASSETS = os.path.join(ROOT, "app", "src", "main", "assets")
API_CLIENT = os.path.join(ROOT, "app", "src", "main", "java", "com", "yckang", "busanbusmap", "api", "ApiClient.kt")

OUT_STATIONS = "subway_stations.tsv"
OUT_TIMETABLE = "subway_timetable.txt"
OUT_HOLIDAYS = "subway_holidays.txt"

BTC_TIMETABLE = "https://apis.data.go.kr/B551542/trainTime/getTrainTime"
TAGO_SEARCH = "https://apis.data.go.kr/1613000/SubwayInfo/GetKwrdFndSubwaySttnList"
TAGO_SCHEDULE = "https://apis.data.go.kr/1613000/SubwayInfo/GetSubwaySttnAcctoSchdulList"
HOLIDAY_API = "https://apis.data.go.kr/B090041/openapi/service/SpcdeInfoService/getRestDeInfo"

# 2021 역 정보 파일은 2호선 호포~양산 5개 역(239~243)을 양산선(S4802)으로 적었다
LINE_BY_CODE = {"S2601": "1", "S2602": "2", "S2603": "3", "S2604": "4", "S4802": "2"}
DONGHAE = "DH"
BGL = "BG"                 # 부산김해경전철
TAGO_LINES = {DONGHAE: "동해", BGL: "부산김해경전철"}   # 앱 노선 코드 → TAGO subwayRouteName
STD_STATIONS = "std_stations_20261120.csv"            # 전국도시철도역사정보표준데이터 (김해경전철 좌표)
GROUP_MAX_METERS = 500     # 같은 이름이고 이만큼 가까우면 한 역(환승역)으로 묶는다

# 원천 파일의 명백한 오류만 비운다 (비우면 앱이 영어 이름을 쓴다). 임의로 다른 값을 넣지 않는다.
#   동해선 센텀 중국어(간체)가 '韩国观光公社'(한국관광공사)로 들어 있음
BLANK_VALUES = {(DONGHAE, "센텀", "zhHans")}


# ---------------------------------------------------------------- 공통
def die(msg, code=1):
    print("\n[오류] " + msg)
    sys.exit(code)


def service_key():
    k = os.environ.get("SUBWAY_SERVICE_KEY")
    if k:
        return k
    try:
        src = open(API_CLIENT, encoding="utf-8").read()
    except OSError:
        die("ApiClient.kt 를 찾지 못했어요: " + API_CLIENT)
    m = re.search(r'API_KEY\s*=\s*"([^"]+)"', src)
    if not m:
        die("ApiClient.kt 에서 API_KEY 를 찾지 못했어요")
    return m.group(1)


CACHE_DIR = None   # main() 에서 tools/_generated/subway_cache/<날짜>/ 로 정한다


def http_json(url, params, key, tries=6):
    kq = key if "%" in key else urllib.parse.quote(key, safe="")
    query = urllib.parse.urlencode(params)
    full = url + "?serviceKey=" + kq + "&" + query
    cache_file = None
    if CACHE_DIR:
        import hashlib
        cache_file = os.path.join(CACHE_DIR, hashlib.sha1((url + "?" + query).encode()).hexdigest() + ".json")
        if os.path.exists(cache_file):
            return json.load(open(cache_file, encoding="utf-8"))
    last = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(full, timeout=40) as r:
                body = r.read().decode("utf-8", "replace")
            if body.lstrip().startswith("<"):
                # 데이터 없음(NODATA)·키 오류는 XML 로 온다
                code = re.search(r"<resultCode>(\d+)</resultCode>", body)
                msg = re.search(r"<(?:resultMsg|returnAuthMsg|errMsg)>([^<]*)<", body)
                if code and code.group(1) == "03":
                    result = None
                else:
                    raise RuntimeError("XML 응답: " + (msg.group(1) if msg else body[:120]))
            else:
                result = json.loads(body)
            if cache_file:
                json.dump(result, open(cache_file, "w", encoding="utf-8"), ensure_ascii=False)
            return result
        except Exception as e:  # noqa: BLE001 - 재시도
            last = e
            time.sleep(3.0 * (i + 1))   # 게이트웨이가 가끔 연결을 끊는다 — 천천히 다시
    raise RuntimeError(f"{url} 호출 실패: {last}")


def as_list(x):
    if x is None or x == "":
        return []
    return x if isinstance(x, list) else [x]


def meters(lat1, lng1, lat2, lng2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def read_text(path):
    raw = open(path, "rb").read()
    # utf-16 은 BOM 이 있을 때만 — 아니면 CP949 바이트도 '성공'으로 잘못 풀린다
    encs = ("utf-16",) if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "cp949")
    for enc in encs:
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    die("인코딩을 알 수 없는 파일: " + path)


def xlsx_rows(path):
    """표준 라이브러리만으로 첫 시트를 읽는다 (원천 XLSX 는 공유 문자열만 쓴다)"""
    z = zipfile.ZipFile(path)
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        x = z.read("xl/sharedStrings.xml").decode("utf-8")
        for si in re.findall(r"<si>(.*?)</si>", x, re.S):
            shared.append(html.unescape("".join(re.findall(r"<t[^>]*>(.*?)</t>", si, re.S))))
    sheet = sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet"))[0]
    x = z.read(sheet).decode("utf-8")
    rows = []
    for r in re.findall(r"<row[^>]*>(.*?)</row>", x, re.S):
        cells = {}
        for c in re.finditer(r'<c r="([A-Z]+)\d+"([^>]*?)(?:/>|>(.*?)</c>)', r, re.S):
            col, attrs, inner = c.group(1), c.group(2), c.group(3) or ""
            v = re.search(r"<v>(.*?)</v>", inner, re.S)
            t = re.search(r"<t[^>]*>(.*?)</t>", inner, re.S)
            if 't="s"' in attrs and v:
                val = shared[int(v.group(1))]
            elif t:
                val = html.unescape(t.group(1))
            else:
                val = v.group(1) if v else ""
            cells[col] = val
        if cells:
            width = max((ord(k) - 64 for k in cells if len(k) == 1), default=0)
            rows.append([cells.get(chr(65 + i), "") for i in range(width)])
    return rows


# ---------------------------------------------------------------- 이름 다듬기
def base_name(name):
    """매칭용 열쇠: 괄호 부역명·'역'·띄어쓰기를 떼고 구분점을 통일"""
    n = re.sub(r"\(.*?\)", "", name or "")
    n = n.replace(".", "·").replace("ㆍ", "·").replace(" ", "").strip()
    if n.endswith("역") and len(n) > 2:
        n = n[:-1]
    return n


def subtitle(name):
    m = re.search(r"\((.*?)\)", name or "")
    return m.group(1).replace(".", "·").strip() if m else ""


def clean_cjk(s):
    s = (s or "").strip()
    # 한자·가나 사이 공백 제거 ('長 林' → '長林')
    s = re.sub(r"(?<=[぀-ヿ㐀-鿿])\s+(?=[぀-ヿ㐀-鿿])", "", s)
    # 가타카나 단어 속 한자 부수 '厶'(U+53B6) → 'ム' (범내골 'ポ厶ネゴル')
    s = re.sub(r"(?<=[゠-ヿ])厶|厶(?=[゠-ヿ])", "ム", s)
    return s


def clean_en(s):
    s = (s or "").strip()
    s = re.sub(r"'{2,}", "'", s)
    return re.sub(r"\s+", " ", s)


# ---------------------------------------------------------------- 역 목록
def need(path):
    if not os.path.exists(path):
        die("원천 파일이 없어요: " + os.path.relpath(path, ROOT) + "  (tools/subway_raw/README.md 참고)")
    return path


def load_localized(line_key, filename):
    """국가철도공단 다국어 역명 XLSX → base → {full, en, ja, zhHans, zhHant}"""
    rows = xlsx_rows(need(os.path.join(RAW, filename)))
    head = rows[0]
    idx = {h: i for i, h in enumerate(head)}
    out = {}
    for r in rows[1:]:
        g = lambda col: r[idx[col]] if idx.get(col) is not None and idx[col] < len(r) else ""
        full = g("역명").strip()
        if not full:
            continue
        rec = {
            "full": full,
            "en": clean_en(g("역명(영문)")),
            "ja": clean_cjk(g("역명(일본어)")),
            "zhHans": clean_cjk(g("역명(중국어간체)")),
            "zhHant": clean_cjk(g("역명(중국어번체)")),
        }
        for k in ("ja", "zhHans", "zhHant"):
            if (line_key, base_name(full), k) in BLANK_VALUES:
                rec[k] = ""
        out[base_name(full)] = rec
    return out


def load_positions(filename):
    rows = list(csv.reader(io.StringIO(read_text(need(os.path.join(RAW, filename))))))
    head = rows[0]
    i_name = head.index("역명") if "역명" in head else head.index("역사명")   # 김해시 파일은 '역사명'
    i_lat, i_lng = head.index("위도"), head.index("경도")
    return {base_name(r[i_name]): (float(r[i_lat]), float(r[i_lng])) for r in rows[1:] if len(r) > i_lng}


def load_std_positions(operator_word, warn):
    """전국도시철도역사정보표준데이터 → 운영기관명에 operator_word 가 든 역의 base → (lat, lng).
    김해 쪽 역은 김해시 경전철 역사 파일과 대조해 150m 넘게 다르면 알린다."""
    rows = list(csv.DictReader(io.StringIO(read_text(need(os.path.join(RAW, STD_STATIONS))))))
    out = {base_name(r["역사명"]): (float(r["역위도"]), float(r["역경도"]))
           for r in rows if operator_word in r.get("운영기관명", "") and r.get("역위도") and r.get("역경도")}
    gimhae = os.path.join(RAW, "pos_bgl_gimhae.csv")
    if os.path.exists(gimhae):
        for b, pos in load_positions("pos_bgl_gimhae.csv").items():
            if b in out and meters(*out[b], *pos) > 150:
                warn.append(f"좌표 차이 {int(meters(*out[b], *pos))}m: 김해경전철 {b} (표준데이터 사용)")
    return out


def build_stations(key, warn):
    # 1~4호선 기본: 역번호(=시간표 역외부코드)·호선·2021 좌표
    info_rows = list(csv.reader(io.StringIO(read_text(need(os.path.join(RAW, "station_info_20210226.csv")))), delimiter="\t"))
    h = info_rows[0]
    I = {name: h.index(name) for name in ("역번호", "역사명", "노선번호", "역위도", "역경도")}
    # 부산교통공사 최신 역명(2026-10-31): 호선+이름으로 맞춘다 (원천에 수영 2호선 번호가 209 로 잘못 들어 있어 번호로는 안 맞춤)
    btc_rows = list(csv.reader(io.StringIO(read_text(need(os.path.join(RAW, "station_names_20261031.csv"))))))
    btc, btc_code = {}, {}
    for r in btc_rows[1:]:
        if len(r) >= 4 and r[0].endswith("호선"):
            rec = (r[2].strip(), clean_en(r[3]))
            btc[(r[0][:-2], base_name(r[2]))] = rec
            k = (r[0][:-2], r[1].strip())
            btc_code[k] = None if k in btc_code else rec   # 같은 번호가 두 번 나오면(수영·광안 209) 번호로는 안 씀
    localized = {ln: load_localized(ln, f"names_line{ln}.xlsx") for ln in ("1", "2", "3", "4")}
    positions = {ln: load_positions(f"pos_line{ln}.csv") for ln in ("1", "2", "3", "4")}

    stations = []
    for r in info_rows[1:]:
        if len(r) <= I["역경도"] or r[I["노선번호"]] not in LINE_BY_CODE:
            continue
        line = LINE_BY_CODE[r[I["노선번호"]]]
        b = base_name(r[I["역사명"]])
        # 이름으로 먼저, 2021 이후 이름이 바뀐 역(시립미술관 → 벡스코)은 역번호로
        rec = btc.get((line, b)) or btc_code.get((line, r[I["역번호"]].strip()))
        if rec is None:
            die(f"{line}호선 '{r[I['역사명']]}' 이(가) 부산교통공사 역명 파일에 없어요")
        name_ko, en = rec
        if base_name(name_ko) != b:
            warn.append(f"역 이름 바뀜(역번호로 맞춤): {line}호선 {r[I['역사명']]} → {name_ko}")
        loc = localized[line].get(base_name(name_ko)) or localized[line].get(b)
        if loc is None:
            die(f"{line}호선 '{name_ko}' 다국어 역명이 없어요 (names_line{line}.xlsx)")
        lat0, lng0 = float(r[I["역위도"]]), float(r[I["역경도"]])
        pos = positions[line].get(base_name(name_ko)) or positions[line].get(b)
        if pos:
            moved = meters(lat0, lng0, *pos)
            if moved > 150:
                warn.append(f"좌표 차이 {int(moved)}m: {line}호선 {name_ko} (2026 역위치 사용)")
            lat, lng = pos
        else:
            warn.append(f"2026 역위치에 없음 → 2021 좌표 사용: {line}호선 {name_ko}")
            lat, lng = lat0, lng0
        stations.append({
            "id": r[I["역번호"]].strip(), "line": line, "nameKo": name_ko, "subKo": subtitle(loc["full"]),
            "en": en or loc["en"], "ja": loc["ja"], "zhHans": loc["zhHans"], "zhHant": loc["zhHant"],
            "lat": lat, "lng": lng,
        })

    # 동해선·부산김해경전철: 국가철도공단 다국어 역명 + 좌표 + TAGO 역 ID (시간표 조회용)
    tago_lines = [
        (DONGHAE, "동해선", load_localized(DONGHAE, "names_donghae.xlsx"), load_positions("pos_donghae.csv")),
        (BGL, "부산김해경전철", load_localized(BGL, "names_bgl.xlsx"), load_std_positions("김해", warn)),
    ]
    if key:
        for line, label, locs, poss in tago_lines:
            for b, loc in sorted(locs.items()):
                pos = poss.get(b)
                if not pos:
                    die(f"{label} 좌표가 없는 역: " + loc["full"])
                found = http_json(TAGO_SEARCH, {"subwayStationName": b, "_type": "json", "numOfRows": "50", "pageNo": "1"}, key)
                items = as_list(((found or {}).get("response", {}).get("body", {}).get("items") or {}).get("item"))
                ids = [it["subwayStationId"] for it in items
                       if it.get("subwayRouteName") == TAGO_LINES[line] and base_name(it.get("subwayStationName")) == b]
                if len(ids) != 1:
                    die(f"TAGO 에서 {label} '{b}' 역 ID 를 하나로 찾지 못했어요: {ids}")
                stations.append({
                    "id": ids[0], "line": line, "nameKo": b, "subKo": subtitle(loc["full"]),
                    "en": loc["en"], "ja": loc["ja"], "zhHans": loc["zhHans"], "zhHant": loc["zhHant"],
                    "lat": pos[0], "lng": pos[1],
                })
                time.sleep(0.1)

    # 환승 묶음: 같은 이름 + 가까움
    groups = []
    for s in stations:
        for g in groups:
            first = g[0]
            if base_name(first["nameKo"]) == base_name(s["nameKo"]) and meters(first["lat"], first["lng"], s["lat"], s["lng"]) <= GROUP_MAX_METERS:
                g.append(s)
                break
        else:
            groups.append([s])
    for g in groups:
        for s in g:
            s["group"] = g[0]["id"]
    return stations


def read_stations(path):
    """이미 만든 역 목록 TSV 를 읽는다 — 공개 저장소 자동 갱신용 (원천 파일 없이 시간표·공휴일만 새로 받을 때)"""
    rows = [ln.rstrip("\n").split("\t") for ln in open(need(path), encoding="utf-8") if ln.strip() and not ln.startswith("#")]
    if len(rows) < 2:
        die("역 목록이 비어 있어요: " + path)
    head, out = rows[0], []
    for r in rows[1:]:
        d = dict(zip(head, r + [""] * (len(head) - len(r))))
        d["lat"], d["lng"] = float(d["lat"]), float(d["lng"])
        out.append(d)
    return out


def write_stations(stations, path):
    cols = ["id", "line", "group", "nameKo", "subKo", "en", "ja", "zhHans", "zhHant", "lat", "lng"]
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("# 부산 도시철도 역 (부산교통공사·국가철도공단·국토교통부 TAGO·전국도시철도역사정보표준데이터) — tools/update_subway_data.py 로 생성\n")
        f.write("\t".join(cols) + "\n")
        for s in stations:
            vals = [s[c] if not isinstance(s[c], float) else f"{s[c]:.6f}" for c in cols]
            f.write("\t".join(str(v).replace("\t", " ") for v in vals) + "\n")


# ---------------------------------------------------------------- 시간표
def hhmmss_to_sec(t):
    t = t.replace(":", "")
    if not re.fullmatch(r"\d{6}", t):
        return None
    return int(t[:2]) * 3600 + int(t[2:4]) * 60 + int(t[4:])


def btc_dest(dest, line_ids, mapped):
    """
    종착역 코드를 역 목록의 역으로 맞춘다. 3·4호선은 종착 열차를 실제 역이 아닌 다음 번호(318·415, 차량기지 쪽)로
    적는다 → 같은 호선에서 번호가 가장 가까운 역(대저 317·안평 414)으로. 2 넘게 차이 나면 모르는 코드로 둔다.
    """
    if dest in line_ids or not dest.isdigit():
        return dest
    near = min(line_ids, key=lambda i: abs(int(i) - int(dest)))
    if abs(int(near) - int(dest)) <= 2:
        mapped[dest] = near
        return near
    return dest


def fetch_btc(station_id, key, line_ids, mapped):
    """→ {(day, dir): [(sec, dest)]}"""
    out = defaultdict(list)
    page, got, total = 1, 0, None
    while True:
        j = http_json(BTC_TIMETABLE, {"act": "json", "scode": station_id, "numOfRows": "1000", "pageNo": str(page)}, key)
        if j is None:
            break
        body = j.get("body", {})
        items = as_list((body.get("items") or {}).get("item"))
        total = int(body.get("totalCount") or 0)
        for it in items:
            sec = hhmmss_to_sec(it.get("arrtime", ""))
            dest = btc_dest((it.get("endcode") or "").strip(), line_ids, mapped)
            if sec is None or not dest or dest == station_id:
                continue   # 이 역에서 끝나는 열차는 탈 수 없다
            out[(it["dayType"], it["updown"])].append((sec, dest))
        got += len(items)
        if not items or got >= total:
            break
        page += 1
        time.sleep(0.1)
    return out


def fetch_tago(station_id, key, notes, line, line_ids):
    """
    TAGO 역별 시간표. 방향은 TAGO 의 U/D 를 믿지 않고 종착역이 역 순서상 어느 쪽인지로 나눈다:
    부산김해경전철은 U·D 목록이 방향이 아니라 열차를 반씩 나눈 목록이라 두 목록에 사상행·가야대행이 섞여 온다(12/11 확인).
    방향 '1' = 역 ID 가 큰 쪽(동해선 태화강·김해경전철 가야대), '0' = 작은 쪽(부전·사상).
    """
    order = {sid: i for i, sid in enumerate(line_ids)}
    out = defaultdict(list)
    for day, dc in (("1", "01"), ("2", "02"), ("3", "03")):
        for d0, ud in (("0", "U"), ("1", "D")):
            page = 1
            while True:
                j = http_json(TAGO_SCHEDULE, {"subwayStationId": station_id, "dailyTypeCode": dc, "upDownTypeCode": ud,
                                              "_type": "json", "numOfRows": "500", "pageNo": str(page)}, key)
                body = (j or {}).get("response", {}).get("body", {})
                items = as_list((body.get("items") or {}).get("item"))
                for it in items:
                    t = it.get("depTime") if it.get("depTime") not in (None, "", "0") else it.get("arrTime")
                    sec = hhmmss_to_sec(str(t or ""))
                    dest = (it.get("endSubwayStationId") or "").strip()
                    if sec is None or not dest or dest == station_id:
                        continue
                    if sec < 3 * 3600:      # TAGO 는 자정 넘은 열차를 00시로 적는다 → 전날 시간표의 24시 이후
                        sec += 24 * 3600
                    if dest in order and station_id in order:
                        d = "1" if order[dest] > order[station_id] else "0"
                    else:
                        d = d0
                    out[(day, d)].append((sec, dest))
                total = int(body.get("totalCount") or 0)
                if not items or page * 500 >= total:
                    break
                page += 1
            time.sleep(0.05)
    for d in ("0", "1"):
        if not out.get(("2", d)) and out.get(("3", d)):
            out[("2", d)] = list(out[("3", d)])
            notes.add(("동해선" if line == DONGHAE else "부산김해경전철") + "은 토요일 시간표가 없어 주말(휴일) 시간표를 토요일에도 써요")
    return out


def fmt_sec(sec):
    return f"{sec // 3600:02d}{sec % 3600 // 60:02d}{sec % 60:02d}"


def build_timetable(stations, key, warn, notes):
    lines = []
    total_trains = 0
    known = {s["id"] for s in stations}
    ids_by_line = defaultdict(list)
    for s in stations:
        ids_by_line[s["line"]].append(s["id"])
    for ln in TAGO_LINES:
        ids_by_line[ln].sort()   # TAGO 역 ID 는 노선 순서대로 번호가 붙어 있다 (MTRKRK6K110 부전 … K132 태화강)
    mapped = {}
    unknown_dest = Counter()
    for n, s in enumerate(stations, 1):
        sid = s["id"]
        print(f"\r  시간표 받는 중 {n}/{len(stations)} {s['nameKo']:<12}", end="", flush=True)
        table = fetch_tago(sid, key, notes, s["line"], ids_by_line[s["line"]]) if s["line"] in TAGO_LINES else fetch_btc(sid, key, ids_by_line[s["line"]], mapped)
        if not table:
            warn.append(f"시간표 없음: {s['nameKo']}({sid})")
            continue
        for d in ("0", "1"):
            dests = Counter(dest for (day, dd), rows in table.items() if dd == d for _, dest in rows)
            if not dests:
                continue
            default = dests.most_common(1)[0][0]
            for day in ("1", "2", "3"):
                rows = sorted(set(table.get((day, d), [])))
                if not rows:
                    warn.append(f"{s['nameKo']}({sid}) {'평일토휴'[int(day)-1]} {d}방향 시간표 비어 있음")
                    continue
                for _, dest in rows:
                    if dest not in known:
                        unknown_dest[dest] += 1
                entries = [fmt_sec(sec) + ("" if dest == default else "/" + dest) for sec, dest in rows]
                lines.append(f"{sid}|{day}|{d}|{default}|{' '.join(entries)}")
                total_trains += len(rows)
        time.sleep(0.1)
    print()
    for code, to in sorted(mapped.items()):
        notes.add(f"종착 코드 {code} → 역 {to} 으로 맞춤 (역 목록에 없는 번호, 차량기지 쪽으로 보임)")
    for dest, cnt in unknown_dest.items():
        warn.append(f"역 목록에 없는 종착역 코드 {dest} ({cnt}회) — 앱은 '○○행' 없이 보여 줘요")
    return lines, total_trains


def write_timetable(lines, path, fetched):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("# 부산 도시철도 열차 시간표 — 실시간 아님. tools/update_subway_data.py 로 생성\n")
        f.write("# 원천: 부산교통공사_부산도시철도 열차시각표 조회 서비스(1~4호선), 국토교통부_(TAGO)_지하철정보(동해선·부산김해경전철)\n")
        f.write("# 형식: 역ID|요일(1평일 2토 3휴일)|방향|대표 종착역|HHMMSS[/종착역] ... (24시 이후 = 자정 넘은 열차)\n")
        f.write(f"#fetched={fetched}\n")
        for ln in lines:
            f.write(ln + "\n")


def compare_timetable(new_lines):
    """지금 앱에 든 시간표와 비교 → (바뀐 줄, 새 줄, 없어진 줄). 앱을 다시 낼지 판단하는 데 쓴다."""
    cur = os.path.join(ASSETS, OUT_TIMETABLE)
    if not os.path.exists(cur):
        return None
    def index(lines):
        out = {}
        for ln in lines:
            if ln.startswith("#") or "|" not in ln:
                continue
            sid, day, d, rest = ln.rstrip("\n").split("|", 3)
            out[(sid, day, d)] = rest
        return out
    old = index(open(cur, encoding="utf-8"))
    new = index(new_lines)
    changed = sum(1 for k in new if k in old and old[k] != new[k])
    return changed, sum(1 for k in new if k not in old), sum(1 for k in old if k not in new)


def build_holidays(key, year):
    rows = []
    for y in (year, year + 1):
        j = http_json(HOLIDAY_API, {"solYear": str(y), "numOfRows": "100", "_type": "json"}, key)
        items = as_list((((j or {}).get("response", {}).get("body", {}).get("items")) or {}).get("item"))
        for it in items:
            if it.get("isHoliday") == "Y":
                rows.append((str(it["locdate"]), it.get("dateName", "")))
    return sorted(set(rows)), [year, year + 1]


def write_holidays(rows, years, path, fetched):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("# 공휴일 (한국천문연구원 특일 정보) — 이 날은 휴일 시간표. tools/update_subway_data.py 로 생성\n")
        f.write(f"#fetched={fetched}\n#years={','.join(map(str, years))}\n")
        for d, name in rows:
            f.write(f"{d}\t{name}\n")


# ---------------------------------------------------------------- 공개 저장소에 올리기 (폰이 달마다 받아 가는 파일)
PUBLISH_SCHEMA = 1
MAX_TRAIN_CHANGE = 0.15   # 지난번 올린 것보다 열차 수가 15% 넘게 바뀌면 개정인지 사람이 볼 때까지 올리지 않는다


def body_lines(text):
    return [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]


def count_trains(body):
    return sum(len(ln.split("|", 4)[4].split()) for ln in body if ln.count("|") >= 4)


def publish(dest, stations, fetched):
    """
    tools/_generated 의 시간표·공휴일을 dest(공개 저장소 subway/v1)에 올릴 모양으로 쓴다:
    subway_timetable.txt.gz (gzip, 시각 0 고정 → 내용이 같으면 바이트도 같음) · subway_holidays.txt · manifest.json.
    모든 역에 시간표가 있고, 지난번 올린 것과 열차 수가 크게 다르지 않을 때만. 내용이 같으면 올리지 않는다.
    @return 새로 썼는지
    """
    import gzip
    import hashlib
    import io
    import json

    os.makedirs(dest, exist_ok=True)
    tt = open(os.path.join(GEN, OUT_TIMETABLE), encoding="utf-8").read()
    hol = open(os.path.join(GEN, OUT_HOLIDAYS), encoding="utf-8").read()
    body = body_lines(tt)
    have = {ln.split("|", 1)[0] for ln in body}
    missing = [f"{s['nameKo']}({s['id']})" for s in stations if s["id"] not in have]
    if missing:
        die(f"시간표가 없는 역 {len(missing)}곳 — 올리지 않아요: " + ", ".join(missing[:10]), 3)
    if not body_lines(hol):
        die("공휴일이 비어 있어요 — 올리지 않아요", 3)
    trains = count_trains(body)

    gz_path = os.path.join(dest, OUT_TIMETABLE + ".gz")
    hol_path = os.path.join(dest, OUT_HOLIDAYS)
    if os.path.exists(gz_path):
        with gzip.open(gz_path, "rt", encoding="utf-8") as f:
            old_body = body_lines(f.read())
        old_trains = count_trains(old_body)
        if old_trains and abs(trains - old_trains) / old_trains > MAX_TRAIN_CHANGE and not FORCE_PUBLISH:
            die(f"열차 수가 {old_trains:,} → {trains:,} 로 {abs(trains - old_trains) * 100 // old_trains}% 바뀌었어요 — "
                "개정인지 사람이 확인할 때까지 올리지 않아요 (확인 뒤 --force-publish)", 3)
        old_hol = body_lines(open(hol_path, encoding="utf-8").read()) if os.path.exists(hol_path) else None
        if old_body == body and old_hol == body_lines(hol):
            print("  지난번 올린 것과 내용이 같아요 — 올리지 않음")
            return False

    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0, compresslevel=9) as g:
        g.write(tt.encode("utf-8"))
    gz = buf.getvalue()
    hol_bytes = hol.encode("utf-8")
    open(gz_path, "wb").write(gz)
    open(hol_path, "wb").write(hol_bytes)
    manifest = {
        "schema": PUBLISH_SCHEMA,
        "fetched": fetched,
        "stations": len(stations),
        "trains": trains,
        "files": {
            OUT_TIMETABLE + ".gz": {"sha256": hashlib.sha256(gz).hexdigest(), "bytes": len(gz)},
            OUT_HOLIDAYS: {"sha256": hashlib.sha256(hol_bytes).hexdigest(), "bytes": len(hol_bytes)},
        },
    }
    with open(os.path.join(dest, "manifest.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"  올릴 파일 씀 → {dest} (시간표 {len(gz):,}바이트 gzip, 열차 {trains:,}회, 받은 날 {fetched})")
    return True


FORCE_PUBLISH = False


# ---------------------------------------------------------------- 적용
def apply(files):
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    bdir = os.path.join(BACKUP, "subway_" + stamp)
    os.makedirs(bdir, exist_ok=True)
    for name in files:
        cur = os.path.join(ASSETS, name)
        if os.path.exists(cur):
            shutil.copy2(cur, os.path.join(bdir, name))
        shutil.copy2(os.path.join(GEN, name), cur)
    print(f"  적용 완료 → app/src/main/assets/  (이전 파일 백업: tools/_backup/subway_{stamp}/)")


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    ap = argparse.ArgumentParser(description="부산 도시철도 역·시간표 데이터 갱신")
    ap.add_argument("--apply", action="store_true", help="묻지 않고 적용")
    ap.add_argument("--stage", action="store_true", help="만들기만 하고 적용하지 않음")
    ap.add_argument("--stations-only", action="store_true", help="역 목록만 (1~4호선, API 호출 없음)")
    ap.add_argument("--stations-from", metavar="TSV", help="역 목록을 원천 파일 대신 이 TSV 에서 (공개 저장소 자동 갱신용)")
    ap.add_argument("--publish", metavar="DIR", help="앱 자산 대신 공개 저장소 폴더(subway/v1)에 올릴 모양으로 씀")
    ap.add_argument("--from-assets", action="store_true", help="--publish 와 함께: API 를 부르지 않고 지금 앱 자산을 그대로 올림")
    ap.add_argument("--force-publish", action="store_true", help="열차 수가 크게 바뀌어도 올림 (개정을 확인한 뒤)")
    args = ap.parse_args()
    global FORCE_PUBLISH
    FORCE_PUBLISH = args.force_publish

    if args.publish and args.from_assets:
        # 처음 한 번(또는 PC 에서 앱 자산을 직접 갱신한 뒤): 지금 앱에 든 시간표를 그대로 공개 저장소 모양으로
        os.makedirs(GEN, exist_ok=True)
        for name in (OUT_STATIONS, OUT_TIMETABLE, OUT_HOLIDAYS):
            shutil.copy2(os.path.join(ASSETS, name), os.path.join(GEN, name))
        fetched = next((ln.split("=", 1)[1].strip() for ln in open(os.path.join(ASSETS, OUT_TIMETABLE), encoding="utf-8")
                        if ln.startswith("#fetched=")), "")
        stations = read_stations(os.path.join(ASSETS, OUT_STATIONS))
        if publish(args.publish, stations, fetched):
            shutil.copy2(os.path.join(ASSETS, OUT_STATIONS), os.path.join(args.publish, OUT_STATIONS))
        return

    os.makedirs(GEN, exist_ok=True)
    kst = datetime.timezone(datetime.timedelta(hours=9))
    today = datetime.datetime.now(kst).date()
    fetched = today.isoformat()
    key = None if args.stations_only else service_key()
    warn, notes = [], set()
    global CACHE_DIR
    CACHE_DIR = os.path.join(GEN, "subway_cache", fetched)   # 같은 날 다시 돌리면 받은 응답을 다시 쓴다
    os.makedirs(CACHE_DIR, exist_ok=True)

    print("[1/3] 역 목록 만드는 중")
    stations = read_stations(args.stations_from) if args.stations_from else build_stations(key, warn)
    write_stations(stations, os.path.join(GEN, OUT_STATIONS))
    per_line = Counter(s["line"] for s in stations)
    groups = Counter(s["group"] for s in stations)
    print(f"  역 {len(stations)}곳 ({', '.join(f'{k}:{v}' for k, v in sorted(per_line.items()))}), 환승 묶음 {sum(1 for v in groups.values() if v > 1)}곳")
    files = [OUT_STATIONS]

    if not args.stations_only:
        print("[2/3] 시간표 받는 중 (역마다 1~2번 호출)")
        lines, trains = build_timetable(stations, key, warn, notes)
        write_timetable(lines, os.path.join(GEN, OUT_TIMETABLE), fetched)
        print(f"  시간표 {len(lines)}줄, 열차 {trains:,}회")
        diff = None if args.publish else compare_timetable(lines)
        if diff is not None:
            changed, added, removed = diff
            if changed or added or removed:
                print(f"  지금 앱 시간표와 비교: 바뀐 줄 {changed} · 새 줄 {added} · 없어진 줄 {removed}  → 적용하고 앱을 새로 내야 해요")
            else:
                print("  지금 앱 시간표와 같아요 (개정 없음 — 공휴일만 바뀌었는지 확인)")
        print("[3/3] 공휴일 받는 중")
        hol, years = build_holidays(key, today.year)
        write_holidays(hol, years, os.path.join(GEN, OUT_HOLIDAYS), fetched)
        print(f"  공휴일 {len(hol)}일 ({years[0]}~{years[1]})")
        files += [OUT_TIMETABLE, OUT_HOLIDAYS]

    for n in sorted(notes):
        print("  참고: " + n)
    if warn:
        print(f"\n확인할 것 {len(warn)}건:")
        for w in warn:
            print("  - " + w)

    print("\n만든 파일: tools/_generated/ → " + ", ".join(files))
    if args.publish:
        if args.stations_only:
            die("--publish 는 시간표까지 받아야 해요 (--stations-only 와 같이 못 씀)")
        if warn:
            die(f"확인할 것 {len(warn)}건이 있어 올리지 않아요 (일부 역·요일 시간표가 비었을 수 있음)", 3)
        publish(args.publish, stations, fetched)
        return
    if args.stage:
        return
    if not args.apply:
        ans = input("app/src/main/assets 에 적용할까요? [Y/N] ").strip().lower()
        if ans not in ("y", "yes", "ㅛ"):
            print("  적용하지 않았어요.")
            return
    apply(files)


if __name__ == "__main__":
    main()
