"""장사온도 실데이터 어댑터 — 주소→좌표(카카오 로컬) · 예보(기상청 단기예보) · 상권(소상공인 상가정보).

아래 두 환경변수가 모두 있을 때 쓰인다(BIZPULSE_DATA_MODE=demo로 막지 않는 한). 키는 코드·로그·응답에 남기지 않는다.
  KAKAO_REST_API_KEY       카카오 디벨로퍼스 REST API 키
  DATA_GO_KR_SERVICE_KEY   공공데이터포털 인증키 (기상청_단기예보 조회서비스 + 소상공인시장진흥공단_상가(상권)정보_API)

같은 날 다시 물으면 같은 답이 나오게 했다.
  · 예보는 그날 05시 발표분을 하루 내내 쓴다(05:10 전에는 전날 23시 발표분).
  · 상권 집계와 주소 좌표는 하루 동안 기억해 둔다.
"""
import asyncio
import logging
import math
import os
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import time as clock
from urllib.parse import unquote

import httpx

import bizpulse_tools as core

logging.getLogger("httpx").setLevel(logging.WARNING)  # 요청 주소(인증키 포함)가 로그에 찍히지 않게 한다

KAKAO_URL = "https://dapi.kakao.com/v2/local/search/address.json"
KAKAO_KEYWORD_URL = "https://dapi.kakao.com/v2/local/search/keyword.json"  # 못 찾은 주소에 비슷한 장소를 알려 줄 때만 쓴다
KMA_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getVilageFcst"
SEMAS_URL = "https://apis.data.go.kr/B553077/api/open/sdsc2"
KMA_SOURCE = "기상청 단기예보"
SEMAS_SOURCE = "소상공인시장진흥공단 상가(상권)정보"

RADIUS_M = 300
OPEN_HOURS = range(7, 22)  # 07~21시 예보로 하루를 본다
# 반경 안 전체 업소 수 → 상권 밀집 수준. 2026-12-02에 실제 응답 23곳을 보고 정했다.
#   대도시 중심 상권 1,218~3,358곳 · 역세권과 동네 중심 상권 511~1,622곳 · 주거지 안쪽 240~296곳 · 읍면 0~134곳
DENSITY_HIGH, DENSITY_MID = 1000, 300
SKY = {1: "맑음", 3: "구름많음", 4: "흐림"}
PRECIPITATION = {1: "비", 2: "비 또는 눈", 3: "눈", 4: "소나기"}
# 사용자가 흔히 쓰는 말 → 업종 분류 이름에서 찾을 낱말
ALIASES = {"커피숍": "카페", "커피전문점": "카페", "베이커리": "빵", "빵집": "빵", "한식당": "한식",
           "분식집": "분식", "일식집": "일식", "중국집": "중식"}


class AddressProblem(Exception):
    def __init__(self, reason: str, notice: str):
        super().__init__(reason)
        self.reason, self.notice = reason, notice


@dataclass(frozen=True)
class Place:
    lat: float
    lon: float
    name: str


class _Cache:
    def __init__(self, ttl_s: float, limit: int = 2000):
        self._ttl, self._limit, self._items = ttl_s, limit, {}

    def get(self, key):
        hit = self._items.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        self._items.pop(key, None)
        return None

    def put(self, key, value):
        if len(self._items) >= self._limit:
            self._items.pop(next(iter(self._items)))
        self._items[key] = (time.monotonic() + self._ttl, value)


def to_grid(lat: float, lon: float) -> tuple[int, int]:
    """위경도 → 기상청 동네예보 격자(5km). 기상청이 공개한 람베르트 정각원추 변환식."""
    re, slat1, slat2 = 6371.00877 / 5.0, math.radians(30.0), math.radians(60.0)
    olon, olat, xo, yo = math.radians(126.0), math.radians(38.0), 43, 136
    sn = math.log(math.cos(slat1) / math.cos(slat2)) / math.log(
        math.tan(math.pi / 4 + slat2 / 2) / math.tan(math.pi / 4 + slat1 / 2))
    sf = math.tan(math.pi / 4 + slat1 / 2) ** sn * math.cos(slat1) / sn
    ro = re * sf / math.tan(math.pi / 4 + olat / 2) ** sn
    ra = re * sf / math.tan(math.pi / 4 + math.radians(lat) / 2) ** sn
    theta = math.radians(lon) - olon
    theta = (theta + math.pi) % (2 * math.pi) - math.pi
    theta *= sn
    return math.floor(ra * math.sin(theta) + xo + 0.5), math.floor(ro - ra * math.cos(theta) + yo + 0.5)


def score_weather(temp_mean: float, pop_max: int, sky: int, wet_hours: int = 0) -> tuple[int, list[str]]:
    """예보값 → 날씨 소비지수 0~100. 같은 예보에는 항상 같은 점수. 계산한 근거를 함께 돌려준다.

    비·눈은 07~21시 가운데 예보된 시간 수로 본다. 강수확률 최대값만 보던 처음 규칙은 아침 한 시간 비에도
    하루 전체를 크게 깎았다(12-03 실제 예보: 7시 한 시간 비 · 최대 60% → -20).
    """
    if wet_hours >= 6:
        rain, why = -30, f"비·눈 예보 {wet_hours}시간"
    elif wet_hours >= 3:
        rain, why = -20, f"비·눈 예보 {wet_hours}시간"
    elif wet_hours >= 1:
        rain, why = -10, f"비·눈 예보 {wet_hours}시간"
    elif pop_max >= 30:
        rain, why = -5, f"비·눈 예보 시각 없음 · 강수확률 최대 {pop_max}%"
    else:
        rain, why = 5, f"비·눈 예보 없음 · 강수확률 최대 {pop_max}%"
    if 10 <= temp_mean < 25:
        temp = 15
    elif 0 <= temp_mean < 10 or 25 <= temp_mean < 30:
        temp = 5
    elif -5 <= temp_mean < 0 or 30 <= temp_mean < 33:
        temp = -5
    else:
        temp = -15
    clear = {1: 10, 3: 5}.get(sky, 0)
    basis = ["기상청 예보(07-21시)만으로 계산 · 기본 60", f"{why} {rain:+d}", f"평균 기온 {temp_mean:.1f}도 {temp:+d}",
             f"하늘 {SKY.get(sky, '흐림')} {clear:+d}"]
    return max(0, min(100, 60 + rain + temp + clear)), basis


def describe_impact(wet: dict[int, list[int]], temp_mean: float, pop_max: int) -> str:
    """예보 → 날씨 대비 한 줄. 비·눈이 오는 시각을 준비 행동과 잇는다. 수량은 넣지 않는다."""
    notes = []
    if wet:
        gear = "가게 앞 미끄럼 대비(매트·제설 도구)" if any(code in (2, 3) for code in wet) else "우산꽂이와 입구 매트"
        notes.append(f"{describe_wet_hours(wet)} 예보가 있습니다. 그 시간대에는 방문 손님이 줄 수 있으니 {gear}를 미리 준비하세요.")
    elif pop_max >= 60:
        notes.append(f"비나 눈이 오는 시각은 예보에 없지만 강수확률이 최대 {pop_max}%입니다. 우산꽂이를 꺼내 두세요.")
    if temp_mean < 0:
        notes.append("영하권 추위가 예보됐습니다. 출입문 틈바람과 난방을 개점 전에 점검하세요.")
    elif temp_mean >= 30:
        notes.append("무더위가 예보됐습니다. 냉방을 개점 전에 켜 두세요.")
    return " ".join(notes) or "날씨로 인한 큰 변수는 없습니다."


def describe_wet_hours(wet: dict[int, list[int]]) -> str | None:
    """강수 형태가 예보된 시각 → '18-21시 비'. 예보가 1시간 단위라 시각을 그대로 잇는다.

    하늘 상태는 하루 중 가장 많이 나온 값이라, 맑은 날 저녁에만 비가 오면 '맑음 · 비'가 되어 읽기 어려웠다(12-03 실제 예보).
    사용자에게 보이는 글에는 물결표를 쓰지 않는다: 빌더의 웹 화면(Playground)이 답을 마크다운으로 그려서, 물결표 두 개
    사이의 글자(「11~21시 비 · 기온 4~10도」의 가운데)에 취소선을 긋는다(12-05 Playground에서 확인). 범위는 붙임표로 쓴다.
    """
    if not wet:
        return None
    kinds = "·".join(PRECIPITATION.get(code, "강수") for code in sorted(wet))
    spans = []
    for hour in sorted({hour for hours in wet.values() for hour in hours}):
        if spans and hour == spans[-1][1] + 1:
            spans[-1] = (spans[-1][0], hour)
        else:
            spans.append((hour, hour))
    if spans == [(OPEN_HOURS[0], OPEN_HOURS[-1])]:
        return f"종일 {kinds}"
    if len(spans) > 2:
        return f"{spans[0][0]}-{spans[-1][1]}시 사이 가끔 {kinds}"
    return " · ".join(f"{a}시" if a == b else f"{a}-{b}시" for a, b in spans) + f" {kinds}"


def summarise_forecast(data: dict, day) -> dict:
    """단기예보 응답에서 그날 07~21시 값을 뽑아 출력 항목으로 만든다."""
    try:
        header = data["response"]["header"]
        if header["resultCode"] != "00":
            raise RuntimeError(f"기상청 응답 코드 {header['resultCode']}")
        values = {"TMP": [], "POP": [], "PTY": [], "SKY": []}
        wet = {}  # 강수 형태 코드 → 예보된 시각
        for item in data["response"]["body"]["items"]["item"]:
            hour = int(item["fcstTime"][:2])
            if item["fcstDate"] == f"{day:%Y%m%d}" and hour in OPEN_HOURS and item["category"] in values:
                value = float(item["fcstValue"])
                values[item["category"]].append(value)
                if item["category"] == "PTY" and int(value):
                    wet.setdefault(int(value), []).append(hour)
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("기상청 응답 형식이 다름") from None
    if not (values["TMP"] and values["POP"] and values["SKY"]):
        raise RuntimeError("기상청 응답에 그날 예보가 없음")
    temp_mean = round(sum(values["TMP"]) / len(values["TMP"]), 1)
    pop_max = int(max(values["POP"]))
    # 가장 많이 나온 하늘 상태. 같으면 더 흐린 쪽.
    sky = max(Counter(int(v) for v in values["SKY"]).items(), key=lambda kv: (kv[1], kv[0]))[0]
    wet_hours = len({hour for hours in wet.values() for hour in hours})
    score, basis = score_weather(temp_mean, pop_max, sky, wet_hours)
    low, high = (int(f"{v:.0f}") for v in (min(values["TMP"]), max(values["TMP"])))
    condition = " · ".join(filter(None, (
        SKY.get(sky, "흐림"), describe_wet_hours(wet),
        # 영하가 섞이면 붙임표가 음수 부호와 겹치므로(-4-3도) 기온 범위는 말로 쓴다.
        f"기온 {low}도" if low == high else f"기온 {low}도에서 {high}도", f"강수확률 최대 {pop_max}% (07-21시 예보)")))
    return {"weather_score": score, "score_basis": basis, "weather_condition": condition,
            "temperature": temp_mean, "precipitation_prob": pop_max,
            "impact_summary": describe_impact(wet, temp_mean, pop_max)}


def pick_category(store_type: str, small: list[dict], middle: list[dict]):
    """사용자가 말한 업종 → (조회 인자 이름, 업종 코드, 분류 이름). 못 찾으면 None."""
    word = "".join(store_type.split())
    term = ALIASES.get(word, word)
    rows = [("indsSclsCd", r.get("indsSclsCd"), r.get("indsSclsNm")) for r in small] + \
           [("indsMclsCd", r.get("indsMclsCd"), r.get("indsMclsNm")) for r in middle]
    rows = sorted({r for r in rows if r[1] and r[2]}, key=lambda r: (len(r[1]) != 6, r[1]))
    exact = [r for r in rows if "".join(r[2].split()) == term]
    partial = sorted((r for r in rows if term in "".join(r[2].split())), key=lambda r: (len(r[2]), r[1]))
    inside = sorted((r for r in rows if "".join(r[2].split()) in word), key=lambda r: (-len(r[2]), r[1]))
    found = exact or partial or inside
    return found[0] if found else None


def _field(data: dict, name: str):
    """상가정보 응답은 header(resultCode·stdrYm)와 body(items·totalCount)로 나뉜다(12-02 실제 응답 확인)."""
    for part in (data.get("body") or {}, data.get("header") or {}, data):
        if isinstance(part, dict) and part.get(name) is not None:
            return part[name]
    return None


class LiveSources:
    def __init__(self, *, kakao_key: str, data_key: str, transport=None, now=None):
        self._kakao_key = kakao_key
        # 포털이 주는 '인코딩' 키를 넣어도 되게 한다(요청할 때 한 번만 인코딩되도록).
        self._data_key = unquote(data_key) if "%" in data_key else data_key
        self._transport = transport
        self._now = now or (lambda: datetime.now(core.KST))
        self._client = None
        self._places = _Cache(24 * 3600)
        self._counts = _Cache(24 * 3600)
        self._codes = _Cache(24 * 3600)
        self._forecasts = _Cache(24 * 3600)

    async def _get(self, url: str, params: dict, headers: dict | None = None) -> dict:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(2.5, connect=1.5), transport=self._transport)
        try:
            response = await self._client.get(url, params=params, headers=headers)
        except httpx.HTTPError as error:  # 예외 글에 주소(인증키)가 들어갈 수 있어 종류만 남긴다
            raise RuntimeError(f"자료 제공처 연결 실패 {type(error).__name__}") from None
        # 공공데이터포털은 등록되지 않은 키에 403을, 카카오는 틀린 키에 401을 준다(12-02 · 12-03 확인).
        # 카카오의 401 본문에는 보낸 키가 그대로 적혀 있으므로 본문은 어디에도 옮기지 않는다.
        if response.status_code in (401, 403):
            raise RuntimeError(f"자료 제공처 HTTP {response.status_code}(인증키 미등록·만료일 수 있음)")
        if response.status_code != 200:
            raise RuntimeError(f"자료 제공처 HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError:  # 예전 방식의 오류 응답은 XML로 온다
            raise RuntimeError("자료 제공처가 JSON이 아닌 응답을 줌(인증키 미등록·한도 초과일 수 있음)") from None
        if not isinstance(data, dict):
            raise RuntimeError("자료 제공처 응답 형식이 다름")
        return data

    async def _similar_places(self, text: str) -> str:
        """주소 검색에 아무것도 없을 때 장소 이름으로 찾아 본다. 「강남역」처럼 주소 대신 이름을 말한 경우다.

        찾은 곳을 좌표로 쓰지는 않는다. 같은 이름이 여러 곳일 수 있어, 주소를 알려 주고 사용자가 고르게 한다.
        """
        try:
            data = await self._get(KAKAO_KEYWORD_URL, {"query": text, "size": 5},
                                   {"Authorization": f"KakaoAK {self._kakao_key}"})
        except RuntimeError:
            return ""
        hints = {}
        for doc in data.get("documents") or []:
            where = isinstance(doc, dict) and (doc.get("road_address_name") or doc.get("address_name"))
            if where and doc.get("place_name"):
                hints.setdefault(where, doc["place_name"])
        return " / ".join(f"「{name}」 {where}" for where, name in list(hints.items())[:2])

    async def geocode(self, address: str) -> Place:
        key = " ".join(address.split())
        hit = self._places.get(key)
        if hit is None:
            data = await self._get(KAKAO_URL, {"query": key, "size": 10},
                                   {"Authorization": f"KakaoAK {self._kakao_key}"})
            documents = [doc for doc in data.get("documents") or [] if isinstance(doc, dict)]
            # 같은 번호에 지상·지하 주소가 함께 검색되면(양화로 45 / 양화로 지하 45) 사용자가 말한 쪽 하나로 본다.
            # 이렇게 하지 않으면 시·구까지 정확히 말한 주소도 「여러 곳」으로 되묻게 된다(12-05 실자료에서 확인).
            wants_basement = "지하" in key
            spots = {}
            for doc in documents:
                if doc.get("address_type") in ("ROAD_ADDR", "REGION_ADDR") and doc.get("x") and doc.get("y"):
                    name = doc.get("address_name") or key
                    spot = " ".join(part for part in name.split() if part != "지하")
                    kept = spots.get(spot)
                    if kept is None or (("지하" in name.split()) == wants_basement
                                        and ("지하" in kept[0].split()) != wants_basement):
                        spots[spot] = (name, doc)
            found = dict(spots.values())
            if not found:
                similar = "" if documents else await self._similar_places(key)
                hit = AddressProblem("address_not_found", (
                    f"이 주소를 찾지 못했습니다. 이름이 비슷한 장소: {similar}. 맞는 곳이 있으면 그 주소로 다시 알려 주세요."
                    if similar else "이 주소를 찾지 못했습니다. 도로명과 건물번호(또는 지번)까지 넣어 다시 알려 주세요."))
            elif len(found) > 1:
                names = ", ".join(sorted(found)[:3])
                hit = AddressProblem("ambiguous_address",
                                     f"같은 주소가 여러 곳에 있습니다({names}). 시·구를 넣어 다시 알려 주세요.")
            else:
                name, doc = next(iter(found.items()))
                try:
                    hit = Place(lat=float(doc["y"]), lon=float(doc["x"]), name=name)
                except (TypeError, ValueError):
                    raise RuntimeError("카카오 응답의 좌표 형식이 다름") from None
            self._places.put(key, hit)
        if isinstance(hit, AddressProblem):
            raise hit
        return hit

    async def weather(self, req: core.WeatherIndexRequest) -> core.WeatherEventIndex:
        try:
            place = await self.geocode(req.address)
        except AddressProblem as problem:
            return core.WeatherEventIndex(status="unavailable", address=req.address, data_mode="unavailable",
                                          reason=problem.reason, notice=problem.notice)
        now = self._now()
        today = now.date()
        if now >= datetime.combine(today, clock(5, 10), core.KST):
            base = datetime.combine(today, clock(5), core.KST)
        else:
            base = datetime.combine(today - timedelta(days=1), clock(23), core.KST)
        nx, ny = to_grid(place.lat, place.lon)
        hit = self._forecasts.get((nx, ny, base))
        mode = "cache" if hit else "live"
        if hit is None:
            data = await self._get(KMA_URL, {
                "serviceKey": self._data_key, "pageNo": 1, "numOfRows": 400, "dataType": "JSON",
                "base_date": f"{base:%Y%m%d}", "base_time": f"{base:%H%M}", "nx": nx, "ny": ny})
            hit = summarise_forecast(data, today)
            self._forecasts.put((nx, ny, base), hit)
        return core.WeatherEventIndex(
            status="success", address=req.address, resolved_address=place.name, data_mode=mode,
            data_source=KMA_SOURCE, as_of=base, for_date=today,
            notice=f"기상청이 {base:%m월 %d일 %H시}에 발표한 예보입니다. 주변 행사와 대기질 자료는 없습니다.", **hit)

    async def _semas(self, operation: str, **params) -> dict:
        data = await self._get(f"{SEMAS_URL}/{operation}", {"serviceKey": self._data_key, "type": "json", **params})
        code = _field(data, "resultCode")
        if code not in ("00", "03"):  # 03 = 해당 자료 없음
            raise RuntimeError(f"상가정보 응답 코드 {code}")
        return data

    async def _count(self, place: Place, **category) -> tuple[int, str | None]:
        data = await self._semas("storeListInRadius", pageNo=1, numOfRows=1, radius=RADIUS_M,
                                 cx=place.lon, cy=place.lat, **category)
        if _field(data, "resultCode") == "03":
            return 0, None
        try:
            return int(_field(data, "totalCount")), _field(data, "stdrYm")
        except (TypeError, ValueError):
            raise RuntimeError("상가정보 응답에 전체 결과 수가 없음") from None

    async def _zone(self, place: Place) -> str | None:
        try:
            data = await self._semas("storeZoneInRadius", radius=RADIUS_M, cx=place.lon, cy=place.lat)
        except RuntimeError:
            return None  # 상권 이름은 있으면 좋은 정보라 실패해도 전체를 막지 않는다
        names = sorted(item.get("mainTrarNm") for item in _field(data, "items") or []
                       if isinstance(item, dict) and item.get("mainTrarNm"))
        return names[0] if names else None

    async def _category(self, store_type: str):
        lists = self._codes.get("all")
        if lists is None:
            try:
                small, middle = await asyncio.gather(self._semas("smallUpjongList"), self._semas("middleUpjongList"))
            except RuntimeError:
                return None
            lists = ([r for r in _field(small, "items") or [] if isinstance(r, dict)],
                     [r for r in _field(middle, "items") or [] if isinstance(r, dict)])
            self._codes.put("all", lists)
        return pick_category(store_type, *lists)

    async def district(self, req: core.CommercialInfoRequest) -> core.CommercialDistrictInfo:
        echo = {"address": req.address, "store_type": req.store_type}
        try:
            place = await self.geocode(req.address)
        except AddressProblem as problem:
            return core.CommercialDistrictInfo(status="unavailable", data_mode="unavailable",
                                               reason=problem.reason, notice=problem.notice, **echo)
        category = await self._category(req.store_type)
        key = (place.lat, place.lon, category[1] if category else None)
        hit = self._counts.get(key)
        mode = "cache" if hit else "live"
        if hit is None:
            async def same():
                return (await self._count(place, **{category[0]: category[1]}))[0] if category else None

            (total, month), same_count, zone = await asyncio.gather(self._count(place), same(), self._zone(place))
            hit = {"total": total, "month": month, "same": same_count, "zone": zone, "fetched": self._now()}
            self._counts.put(key, hit)
        total, month = hit["total"], hit["month"]
        level = "높음" if total >= DENSITY_HIGH else "보통" if total >= DENSITY_MID else "낮음"
        source = SEMAS_SOURCE + (f" (기준 {month[:4]}-{month[4:6]})" if isinstance(month, str) and len(month) >= 6 else "")
        return core.CommercialDistrictInfo(
            status="success", data_mode=mode, data_source=source, as_of=hit["fetched"],
            resolved_address=place.name, district_name=hit["zone"],
            foot_traffic_level=level,
            foot_traffic_basis=(f"반경 {RADIUS_M}m 안 상가업소 {total:,}곳으로 본 상권 밀집 수준입니다"
                                f"({DENSITY_HIGH:,}곳부터 높음 · {DENSITY_MID:,}곳부터 보통). "
                                "유동인구를 직접 잰 값이 아닙니다."),
            competitor_density=(f"반경 {RADIUS_M}m 안 같은 업종({category[2]}) {hit['same']}곳" if category else None),
            notice="공공자료로 조회한 결과입니다. 붐비는 시간대와 주 고객층 자료는 없습니다.", **echo)


def key_status() -> dict:
    return {"kakao": bool(os.environ.get("KAKAO_REST_API_KEY", "").strip()),
            "data_go_kr": bool(os.environ.get("DATA_GO_KR_SERVICE_KEY", "").strip())}


def install() -> dict:
    """환경변수에 키가 둘 다 있으면 실데이터 어댑터를 등록한다. 돌려주는 값은 키가 있는지 여부뿐이다."""
    status = key_status()
    if all(status.values()):
        sources = LiveSources(kakao_key=os.environ["KAKAO_REST_API_KEY"].strip(),
                              data_key=os.environ["DATA_GO_KR_SERVICE_KEY"].strip())
        core.register_live_provider(core.DISTRICT, sources.district)
        core.register_live_provider(core.WEATHER, sources.weather)
    return status
