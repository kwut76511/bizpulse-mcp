"""장사온도(BizPulse Agent) · 세 도구의 계약(입출력 모델)과 규칙.

이 파일은 pydantic만 있으면 돈다(mcp 불필요). server.py가 아래 함수를 그대로 MCP 도구로 내보내고,
로직 엔진(bizpulse.brief)은 맨 아래 call_tool을 어댑터로 바로 쓸 수 있다.

원칙 — 코덱스 로직 엔진과 같은 기준
- 실제 자료가 없으면 수치를 만들지 않는다. status="unavailable"과 이유를 돌려준다.
- 시연 자료는 data_mode="demo"로 표시하고 관측 시각(as_of)을 비워 둔다.
- live/cache 자료는 출처(data_source)와 시간대가 있는 기준 시각(as_of)이 없으면 응답이 만들어지지 않는다.
- 발주 수량·할인·증정은 이 서버가 정하지 않는다. 그런 문구가 섞인 계획은 출력 검증에서 막힌다.
"""
import asyncio
import logging
import os
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

CONTRACT_VERSION = "2026-12-03.1"
KST = timezone(timedelta(hours=9), "KST")
log = logging.getLogger("bizpulse")

DISTRICT = "get_commercial_district_info"
WEATHER = "get_weather_event_index"
PLAN = "generate_store_action_plan"
TOOL_NAMES = (DISTRICT, WEATHER, PLAN)

FootTraffic = Literal["높음", "보통", "낮음"]
DataMode = Literal["demo", "live", "cache", "unavailable"]
Reason = Literal["outside_demo_scope", "live_source_not_configured", "address_not_found", "ambiguous_address",
                 "no_data", "upstream_error"]

ADDRESS_DESC = "매장 도로명 주소 또는 지번 주소. 사용자가 말한 그대로 전달한다 (예: 판교역로 166)"
STORE_DESC = "사용자가 말한 업종 (예: 카페, 베이커리, 한식, 이자카야)"
SCORE_DESC = "get_weather_event_index가 돌려준 weather_score(날씨 소비지수). 0~100 정수"
TRAFFIC_DESC = "get_commercial_district_info가 돌려준 foot_traffic_level(상권 수준). 높음·보통·낮음 중 하나"
SCORE_HIGH, SCORE_MID = 70, 40  # 날씨 소비지수 구간: 70 이상 높음 · 40 이상 보통 · 그 아래 낮음
LIVE_KEY_NAMES = ("KAKAO_REST_API_KEY", "DATA_GO_KR_SERVICE_KEY")


class _Model(BaseModel):
    """모든 입출력의 공통 설정: 모르는 항목 거부 · 형 변환 없음 · 앞뒤 공백 제거."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _no_control(value: str) -> str:
    if _CONTROL.search(value):
        raise ValueError("줄바꿈·제어 문자를 넣을 수 없습니다")
    return value


# ───────────────────────── 입력 ─────────────────────────


class CommercialInfoRequest(_Model):
    address: str = Field(min_length=2, max_length=120, description=ADDRESS_DESC)
    store_type: str = Field(min_length=1, max_length=30, description=STORE_DESC)

    _clean = field_validator("address", "store_type")(_no_control)


class WeatherIndexRequest(_Model):
    address: str = Field(min_length=2, max_length=120, description=ADDRESS_DESC)

    _clean = field_validator("address")(_no_control)


class ActionPlanRequest(_Model):
    store_type: str = Field(min_length=1, max_length=30, description=STORE_DESC)
    weather_score: int = Field(ge=0, le=100, description=SCORE_DESC)
    foot_traffic_level: FootTraffic = Field(description=TRAFFIC_DESC)

    _clean = field_validator("store_type")(_no_control)


# ───────────────────────── 출력 ─────────────────────────


class _Sourced(_Model):
    """상권·예보 응답의 공통 머리. 자료의 성격과 근거를 숨길 수 없게 한다."""

    status: Literal["success", "unavailable"] = Field(
        description="success=이 응답에 자료가 있음 · unavailable=확인된 자료가 없어 수치를 주지 않음"
    )
    address: str = Field(description="조회한 주소 (받은 값 그대로)")
    resolved_address: str | None = Field(
        default=None, description="지도에서 찾은 정식 주소. 사용자가 말한 곳이 맞는지 확인하는 데 쓴다")
    data_mode: DataMode = Field(
        description="demo=고정 시연 자료 · live=방금 조회 · cache=저장해 둔 실제 자료 · unavailable=자료 없음"
    )
    data_source: str | None = Field(default=None, description="자료 출처")
    as_of: AwareDatetime | None = Field(
        default=None, description="자료 기준 시각(시간대 포함 ISO 8601). 시연 자료는 관측 시각이 없어 null"
    )
    reason: Reason | None = Field(default=None, description="unavailable인 이유 코드")
    notice: str = Field(description="사용자에게 그대로 전해도 되는 한 줄 안내")

    @model_validator(mode="after")
    def _provenance(self):
        if self.status == "unavailable":
            if self.data_mode != "unavailable" or self.reason is None:
                raise ValueError("unavailable 응답은 data_mode=unavailable과 reason이 있어야 합니다")
            if self.data_source is not None or self.as_of is not None or self.resolved_address is not None:
                raise ValueError("unavailable 응답에 출처·기준 시각·찾은 주소를 넣을 수 없습니다")
            return self
        if self.data_mode == "unavailable" or self.reason is not None:
            raise ValueError("success 응답은 demo·live·cache 중 하나여야 하고 reason이 없어야 합니다")
        if not self.data_source:
            raise ValueError("success 응답에는 data_source가 있어야 합니다")
        if self.data_mode == "demo":
            if self.as_of is not None:
                raise ValueError("시연 자료에는 관측 시각을 붙이지 않습니다")
        elif self.as_of is None or self.as_of > datetime.now(KST):
            raise ValueError("live·cache 자료에는 미래가 아닌 기준 시각(as_of)이 있어야 합니다")
        return self


class CommercialDistrictInfo(_Sourced):
    store_type: str = Field(description="조회한 업종 (받은 값 그대로)")
    district_name: str | None = Field(default=None, description="상권 이름")
    foot_traffic_level: FootTraffic | None = Field(
        default=None,
        description="상권 수준(높음·보통·낮음). 무엇으로 정했는지는 foot_traffic_basis에 있다. "
                    "generate_store_action_plan에 그대로 넘긴다",
    )
    foot_traffic_basis: str | None = Field(
        default=None, description="foot_traffic_level을 무엇으로 정했는지. 실측이 아니면 그렇게 적혀 있다")
    peak_hours: str | None = Field(default=None, description="붐비는 시간대. 자료가 없으면 null")
    main_demographic: str | None = Field(default=None, description="주 고객층. 자료가 없으면 null")
    competitor_density: str | None = Field(default=None, description="주변 같은 업종 밀집도")

    @model_validator(mode="after")
    def _complete(self):
        figures = (self.district_name, self.foot_traffic_level, self.foot_traffic_basis, self.peak_hours,
                   self.main_demographic, self.competitor_density)
        if self.status == "success" and self.foot_traffic_level is None:
            raise ValueError("success 응답에는 foot_traffic_level이 있어야 합니다")
        if self.status == "unavailable" and any(v is not None for v in figures):
            raise ValueError("unavailable 응답에 상권 수치를 넣을 수 없습니다")
        return self


class LocalEvent(_Model):
    name: str = Field(min_length=1, max_length=80, description="행사 이름")
    verified: bool = Field(description="실제 출처와 날짜로 확인됐는가. false면 카드에 쓰지 않는다")
    event_date: date | None = Field(default=None, description="행사 날짜")
    source: str | None = Field(default=None, description="행사 정보 출처")

    @model_validator(mode="after")
    def _verified_needs_evidence(self):
        if self.verified and (self.event_date is None or not self.source):
            raise ValueError("확인된 행사에는 날짜와 출처가 있어야 합니다")
        return self


class WeatherEventIndex(_Sourced):
    for_date: date | None = Field(default=None, description="예보 대상 날짜(한국 시간 기준)")
    weather_score: int | None = Field(
        default=None, ge=0, le=100,
        description="날씨 소비지수 0~100. 실제 자료에서는 기상청 예보만으로 계산한다(상권·매출은 들어가지 않는다). "
                    "섭씨 온도나 매출 확률이 아니다. generate_store_action_plan에 그대로 넘긴다",
    )
    score_basis: list[str] = Field(default_factory=list, description="weather_score를 계산한 근거")
    weather_condition: str | None = Field(default=None, description="날씨 요약. 비·눈이 예보되면 오는 시각이 들어 있다")
    temperature: float | None = Field(default=None, description="기온(섭씨). 실제 예보에서는 07~21시 평균")
    precipitation_prob: int | None = Field(default=None, ge=0, le=100, description="강수확률(%)")
    air_quality: str | None = Field(default=None, description="대기질. 자료가 없으면 null")
    local_events: list[LocalEvent] = Field(default_factory=list, description="주변 행사")
    impact_summary: str | None = Field(
        default=None, description="예보에 맞춘 날씨 대비 한 줄(규칙으로 만든 문장). 카드에 쓸 때는 글자 그대로 옮긴다")

    @model_validator(mode="after")
    def _complete(self):
        figures = (self.for_date, self.weather_score, self.weather_condition, self.temperature,
                   self.precipitation_prob, self.air_quality, self.impact_summary)
        if self.status == "success":
            if self.weather_score is None:
                raise ValueError("success 응답에는 weather_score가 있어야 합니다")
            if self.data_mode in ("live", "cache") and self.for_date is None:
                raise ValueError("live·cache 예보에는 for_date가 있어야 합니다")
        elif any(v is not None for v in figures) or self.local_events or self.score_basis:
            raise ValueError("unavailable 응답에 예보 수치를 넣을 수 없습니다")
        return self


class InventoryRecommendations(_Model):
    prep_focus: str = Field(min_length=1, description="개점 전에 할 준비 행동. 카드의 「준비」 줄에 글자 그대로 옮긴다")
    check_items: list[str] = Field(min_length=1, description="재고를 확인할 품목")
    order_guidance: str = Field(min_length=1, description="발주에 관한 안내. 수량은 정하지 않는다")


# 매장이 확인하지 않은 수량·할인·증정이 문구에 섞이지 않게 막는 검사.
_UNVERIFIED_OFFER = re.compile(r"\d+\s*(?:%|퍼센트|원|배)|할인|증정|무료|쿠폰|서비스로|1\s*\+\s*1")


class StoreActionPlan(_Model):
    status: Literal["success"]
    generation: Literal["rule_based"] = Field(description="규칙으로 만든 제안. 매출 예측이 아니다")
    store_type: str
    weather_score: int = Field(ge=0, le=100)
    foot_traffic_level: FootTraffic
    demand_outlook: Literal["강함", "보통", "약함"] = Field(
        description=f"날씨 소비지수 구간으로 본 준비 강도. {SCORE_HIGH} 이상 강함 · {SCORE_MID} 이상 보통 · 그 아래 약함")
    action_title: str
    inventory_recommendations: InventoryRecommendations
    promotional_copy: str = Field(
        description="단골 홍보 문구 초안. 할인·증정 약속 없음. 카드의 「단골 문구 초안」 줄에 글자 그대로 옮긴다")
    promo_is_draft: bool = Field(description="true면 사장님 확인 전 초안")
    verified_action: str | None = Field(default=None, description="매장이 확인해 등록한 준비 행동. 없으면 null")
    approved_promo_copy: str | None = Field(default=None, description="매장이 승인한 홍보 문구. 없으면 null")
    kakao_memo_summary: str = Field(description="나와의 채팅방에 보낼 수 있는 메모 초안")
    notice: str

    @model_validator(mode="after")
    def _no_unverified_offer(self):
        generated = (self.inventory_recommendations.prep_focus, self.inventory_recommendations.order_guidance,
                     self.promotional_copy, self.kakao_memo_summary)
        for text in generated:
            found = _UNVERIFIED_OFFER.search(text)
            if found:
                raise ValueError(f"매장이 확인하지 않은 수량·할인 표현이 있습니다: {found.group(0)}")
        return self


# ───────────────────────── 자료 ─────────────────────────

# 패키지 원본 server.py의 고정 응답. 판교역로 166 · 카페에만 해당한다.
DEMO_SOURCE = "패키지 고정 시연 자료"
DEMO_STORE_TYPE = "카페"
_DEMO_ADDRESS = re.compile(r"^(?:경기도?)?(?:성남시)?(?:분당구)?판교역로166$")
DEMO_NOTICE = "시연용 고정 자료입니다. 실제 조사 결과가 아니며 관측 시각이 없습니다."
OUTSIDE_DEMO_NOTICE = (
    "이 매장의 확인된 자료가 아직 없습니다. 지금은 '판교역로 166 · 카페' 시연 자료만 제공하며, "
    "다른 매장의 수치는 만들지 않습니다."
)
NO_LIVE_NOTICE = "실제 자료 연결이 아직 설정되지 않아 이 매장의 자료를 확인하지 못했습니다."
UPSTREAM_NOTICE = "자료 제공처에서 답을 받지 못했습니다. 잠시 뒤 다시 조회해 주세요."

Provider = Callable[[Any], Awaitable[Any]]
_LIVE: dict[str, Provider] = {}


def register_live_provider(tool: str, provider: Provider) -> None:
    """실데이터 어댑터를 붙이는 자리. provider(req)는 해당 도구의 출력 모델을 돌려준다.

    출력 모델이 출처·기준 시각 없는 live/cache 응답을 거부하므로, 어댑터가 근거 없는 수치를 낼 수 없다.
    """
    if tool not in (DISTRICT, WEATHER):
        raise ValueError(f"실데이터를 붙일 수 없는 도구: {tool}")
    _LIVE[tool] = provider


def mode_setting() -> str:
    """BIZPULSE_DATA_MODE에 적힌 값. live · demo가 아니면 'auto'."""
    wanted = os.environ.get("BIZPULSE_DATA_MODE", "").strip().lower()
    return wanted if wanted in ("live", "demo") else "auto"


def server_mode() -> str:
    """BIZPULSE_DATA_MODE=live | demo. 비워 두면 인증키가 둘 다 있을 때 live, 하나라도 없으면 demo.

    배포할 때 이 변수를 빠뜨려도 키만 들어 있으면 실제 자료로 답하게 하려는 것이다(12-03 모의 심사 지적).
    """
    wanted = mode_setting()
    if wanted != "auto":
        return wanted
    return "live" if all(os.environ.get(name, "").strip() for name in LIVE_KEY_NAMES) else "demo"


def is_demo_address(address: str) -> bool:
    return bool(_DEMO_ADDRESS.match("".join(address.split())))


LIVE_TIMEOUT_S = 3.5  # 도구 하나가 자료 제공처를 기다리는 최대 시간
_auto_install_tried = False


def _auto_install() -> None:
    """실데이터 모드인데 어댑터가 없으면 live_sources를 한 번 불러 본다(httpx와 키가 있을 때만 등록된다)."""
    global _auto_install_tried
    if _auto_install_tried:
        return
    _auto_install_tried = True
    try:
        import live_sources
    except ImportError:
        return
    live_sources.install()


async def _from_live(tool: str, req, model, **echo):
    if tool not in _LIVE:
        _auto_install()
    provider = _LIVE.get(tool)
    if provider is None:
        return model(status="unavailable", data_mode="unavailable", reason="live_source_not_configured",
                     notice=NO_LIVE_NOTICE, **echo)
    try:
        answer = await asyncio.wait_for(provider(req), LIVE_TIMEOUT_S)
        if not isinstance(answer, model):
            raise TypeError("어댑터가 약속한 출력 모델을 돌려주지 않았습니다")
        return answer
    except (OSError, TimeoutError, RuntimeError, TypeError, ValidationError) as error:
        # 이유는 종류와 짧은 글만 남긴다(요청 주소·인증키는 예외 글에 넣지 않게 어댑터가 막는다).
        log.warning("%s 실데이터 조회 실패: %s %s", tool, type(error).__name__, str(error)[:120])
        return model(status="unavailable", data_mode="unavailable", reason="upstream_error",
                     notice=UPSTREAM_NOTICE, **echo)


async def district_info(req: CommercialInfoRequest) -> CommercialDistrictInfo:
    echo = {"address": req.address, "store_type": req.store_type}
    if server_mode() == "live":
        return await _from_live(DISTRICT, req, CommercialDistrictInfo, **echo)
    if not (is_demo_address(req.address) and req.store_type == DEMO_STORE_TYPE):
        return CommercialDistrictInfo(status="unavailable", data_mode="unavailable",
                                      reason="outside_demo_scope", notice=OUTSIDE_DEMO_NOTICE, **echo)
    return CommercialDistrictInfo(
        status="success", data_mode="demo", data_source=DEMO_SOURCE, notice=DEMO_NOTICE,
        district_name="판교역 중심상업권역",
        foot_traffic_level="높음",
        peak_hours="08:00~09:30, 11:40~13:30",
        main_demographic="30대 직장인 (비중 64%)",
        competitor_density="반경 300m 내 동종 8개소 (보통)",
        **echo,
    )


async def weather_event_index(req: WeatherIndexRequest) -> WeatherEventIndex:
    echo = {"address": req.address}
    if server_mode() == "live":
        return await _from_live(WEATHER, req, WeatherEventIndex, **echo)
    if not is_demo_address(req.address):
        return WeatherEventIndex(status="unavailable", data_mode="unavailable",
                                 reason="outside_demo_scope", notice=OUTSIDE_DEMO_NOTICE, **echo)
    return WeatherEventIndex(
        status="success", data_mode="demo", data_source=DEMO_SOURCE, notice=DEMO_NOTICE,
        weather_score=88,
        weather_condition="맑음 (체감 영하 5도)",
        temperature=-2.5,
        precipitation_prob=0,
        air_quality="좋음",
        # 원본 샘플의 행사명은 출처·날짜가 없다. 확인되지 않은 행사로 표시해 카드에 쓰이지 않게 한다.
        local_events=[
            LocalEvent(name="알파돔시티 광장 점심 팝업 마켓", verified=False),
            LocalEvent(name="인근 IT기업 신규 프로젝트 출범식", verified=False),
        ],
        impact_summary="한파로 인한 테라스 이용 불가, 따뜻한 음료 및 실내 매장 집중 수요 예상",
        **echo,
    )


# 업종 묶음: (포함 낱말, 재고 확인 품목, 홍보 문구 초안)
_CATEGORIES = (
    (("카페", "커피", "디저트", "찻집"), ("원두", "우유", "컵·뚜껑"),
     "오늘도 커피 준비해 두었습니다. 편하게 들러 주세요."),
    (("베이커리", "빵", "제과"), ("진열할 빵 수량", "포장 봉투·상자", "계산대 잔돈"),
     "오늘 빵 준비해 두었습니다. 편하게 들러 주세요."),
    (("음식점", "식당", "한식", "분식", "이자카야", "주점", "국밥", "고깃집", "치킨", "중식", "일식", "양식"),
     ("주재료", "밥·육수", "포장 용기"), "오늘도 정성껏 준비했습니다. 편하게 들러 주세요."),
)
_GENERAL = (("주력 상품 재고", "포장재", "결제 단말"), "오늘도 문 열었습니다. 편하게 들러 주세요.")
# 준비 문구는 날씨 소비지수 구간이 정한다(같은 매장이면 상권 수준은 늘 같으므로, 날마다 바뀌는 점수가 행동을 바꿔야 한다).
# 상권 수준은 뒤에 붙는 한 문장만 바꾼다. 아홉 조합이 모두 다른 문구다.
_BAND_PREP = {
    "강함": "날씨 지수가 높은 날입니다({high} 이상). 첫 손님 전에 {first}, {second} 재고를 확인하고, "
            "모자라면 오전 중에 채울 수 있게 먼저 챙기세요.",
    "보통": "날씨 지수가 보통인 날입니다({mid}~{below_high}). 평소 준비량을 유지하고, "
            "개점 전에 {first}, {second} 재고가 평소 수준인지 확인하세요.",
    "약함": "날씨 지수가 낮은 날입니다({mid} 미만). 추가 준비는 미루고, {first}, {second}는 남은 재고부터 쓰는 순서를 정하세요.",
}
_DISTRICT_NOTE = {
    ("강함", "높음"): " 주변 상권이 밀집한 곳이라 손님이 한꺼번에 몰릴 수 있으니, 꺼내 둘 것은 개점 전에 꺼내 두세요.",
    ("보통", "높음"): " 주변 상권이 밀집한 곳이니 확인은 개점 전에 마치세요.",
    ("약함", "높음"): " 주변 상권이 밀집한 곳이라 날씨가 풀리는 시간대에는 손님이 돌아올 수 있습니다. 예보의 비·눈 시각을 함께 보세요.",
    ("강함", "낮음"): " 주변 업소가 적은 곳이니, 단골 문구를 오전에 보내는 쪽을 검토하세요.",
    ("보통", "낮음"): " 주변 업소가 적은 곳이니, 단골 문구를 보낼지 오전에 정하세요.",
    ("약함", "낮음"): " 주변 업소가 적은 곳이라 방문 손님이 더 줄 수 있습니다. 단골 문구를 일찍 보내는 쪽을 검토하세요.",
}
ORDER_GUIDANCE = "발주 수량은 이 도구가 정하지 않습니다. 전날 같은 시간대 판매량과 현재 재고를 확인한 뒤 사장님이 결정하세요."
PLAN_NOTICE = "규칙으로 만든 제안입니다. 매출 예측이 아니며, 수량과 할인·증정은 넣지 않았습니다."


async def action_plan(req: ActionPlanRequest) -> StoreActionPlan:
    """같은 입력에는 언제나 같은 계획을 돌려준다(외부 조회 없음)."""
    items, promo = next(((i, p) for words, i, p in _CATEGORIES if any(w in req.store_type for w in words)),
                        _GENERAL)
    outlook = "강함" if req.weather_score >= SCORE_HIGH else "보통" if req.weather_score >= SCORE_MID else "약함"
    prep = _BAND_PREP[outlook].format(first=items[0], second=items[1], high=SCORE_HIGH, mid=SCORE_MID,
                                      below_high=SCORE_HIGH - 1)
    prep += _DISTRICT_NOTE.get((outlook, req.foot_traffic_level), "")
    memo = "\n".join((
        f"[장사온도 {req.weather_score}도 · 날씨 예보로 계산한 지수/100]",
        f"- {req.store_type} · 상권 수준 {req.foot_traffic_level} · 준비 강도 {outlook} (규칙 기반)",
        f"- 준비: {prep}",
        "- 발주: 수량은 재고 확인 후 사장님이 결정",
    ))
    return StoreActionPlan(
        status="success", generation="rule_based",
        store_type=req.store_type, weather_score=req.weather_score, foot_traffic_level=req.foot_traffic_level,
        demand_outlook=outlook,
        action_title="오늘의 장사온도 전략 브리핑",
        inventory_recommendations=InventoryRecommendations(
            prep_focus=prep, check_items=list(items), order_guidance=ORDER_GUIDANCE),
        promotional_copy=promo, promo_is_draft=True,
        kakao_memo_summary=memo, notice=PLAN_NOTICE,
    )


# ───────────────────────── 호출 ─────────────────────────

_FIELD_KO = {"address": "주소", "store_type": "업종", "weather_score": "날씨 소비지수",
             "foot_traffic_level": "상권 수준"}


def explain(error: ValidationError) -> str:
    """pydantic 검증 오류를 한 줄 한국어 안내로 바꾼다."""
    parts = []
    for item in error.errors(include_url=False):
        loc = ".".join(str(x) for x in item["loc"]) or "입력"
        ctx = item.get("ctx") or {}
        message = {
            "missing": "값이 필요합니다",
            "string_type": "문자열이어야 합니다",
            "int_type": "정수여야 합니다",
            "string_too_short": f"{ctx.get('min_length')}자 이상이어야 합니다",
            "string_too_long": f"{ctx.get('max_length')}자 이하여야 합니다",
            "greater_than_equal": f"{ctx.get('ge')} 이상이어야 합니다",
            "less_than_equal": f"{ctx.get('le')} 이하여야 합니다",
            "literal_error": f"{ctx.get('expected')} 중 하나여야 합니다",
            "extra_forbidden": "받지 않는 항목입니다",
        }.get(item["type"]) or item["msg"].removeprefix("Value error, ")
        label = f"{_FIELD_KO[loc]}({loc})" if loc in _FIELD_KO else loc
        if item["type"] == "missing":
            parts.append(f"{label} {message}")
        else:
            parts.append(f"{label} {message} · 받은 값 {str(item.get('input'))[:40]!r}")
    return "입력 오류 — " + " / ".join(parts)


def parse(model, arguments: dict):
    """arguments를 입력 모델로 엄격하게 검증한다. 틀리면 한국어 안내가 담긴 ValueError."""
    try:
        return model(**arguments)
    except ValidationError as error:
        raise ValueError(explain(error)) from None
    except TypeError:
        raise ValueError("입력 오류 — 인자 이름은 문자열이어야 합니다") from None


TOOLS = {
    DISTRICT: (CommercialInfoRequest, district_info),
    WEATHER: (WeatherIndexRequest, weather_event_index),
    PLAN: (ActionPlanRequest, action_plan),
}


async def call_tool(name: str, arguments: dict) -> dict:
    """서버 없이 같은 검증·같은 결과를 얻는 로컬 호출. bizpulse.brief(address, store_type, call_tool)에 넘길 수 있다."""
    if name not in TOOLS:
        raise ValueError(f"없는 도구입니다: {name}")
    request_model, run = TOOLS[name]
    return (await run(parse(request_model, arguments))).model_dump(mode="json")
