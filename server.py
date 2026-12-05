"""장사온도(BizPulse Agent) FastMCP 서버 — 2026 비 마이 에이전트 공모전.

한 프로세스가 두 가지 접속 방식을 함께 연다(빌더 기술 가이드가 12/4에 나오므로 둘 다 준비).
  · SSE              GET  /sse   (+ POST /messages/)
  · Streamable HTTP  POST /mcp   (루트 POST / 도 같은 처리기 — 빌더가 경로 없이 부를 때 대비)
  · 상태 확인         GET  /healthz

실행
  python server.py                          # 내 PC에서만: http://127.0.0.1:8000
  python server.py --host 0.0.0.0           # 배포용. 포트는 --port 또는 환경변수 PORT
  python server.py --stdio                  # 로컬 MCP 클라이언트에 표준입출력으로 연결

환경변수
  PORT                    포트 (기본 8000)
  BIZPULSE_ALLOWED_HOSTS  배포 주소(쉼표 구분). 주면 그 Host로 온 요청만 받는다
  BIZPULSE_DATA_MODE      live | demo. 비워 두면 아래 인증키가 둘 다 있을 때 live, 아니면 demo
  KAKAO_REST_API_KEY, DATA_GO_KR_SERVICE_KEY   live일 때 필요한 인증키 — live_sources.py 참고
"""
import argparse
import contextlib
import importlib.util
import logging
import os
import re
import sys
import time
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Literal

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pydantic import Field  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402
from starlette.routing import Route  # noqa: E402

try:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP  # noqa: E402
    SDK_LINE = 1
except ModuleNotFoundError:  # mcp 2.x에서는 같은 클래스의 이름이 MCPServer다
    from mcp.server.mcpserver import MCPServer as FastMCP  # noqa: E402
    SDK_LINE = 2
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

import bizpulse_tools as core  # noqa: E402

SERVER_NAME = "BizPulse_Agent"
SERVER_VERSION = "0.4.0"
SSE_PATH = "/sse"
HTTP_PATH = "/mcp"
log = logging.getLogger("bizpulse")

CARD = "get_morning_briefing_card"


def _load_brief():
    """코덱스의 카드 조립 함수 bizpulse.brief()를 원본 그대로 불러온다(고치지 않는다).

    배포 이미지에서는 server.py 옆에 복사해 둔 bizpulse.py, 개발 폴더에서는 02_… 폴더의 원본을 쓴다.
    파일이 없으면 None — 그때는 카드 도구를 등록하지 않고 기존 세 도구만 연다.
    """
    here = Path(__file__).resolve().parent
    for path in (here / "bizpulse.py", here.parent.parent / "02_오픈AI_ASTRA62_로직엔진" / "bizpulse.py"):
        if path.is_file():
            spec = importlib.util.spec_from_file_location("bizpulse_engine", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module.brief
    return None


_brief = _load_brief()

INSTRUCTIONS = (
    "장사온도: 소상공인의 아침 운영 브리핑용 도구. "
    + ("브리핑 카드는 get_morning_briefing_card 하나로 받는다 — 서버가 세 조회를 차례로 실행해 완성한 카드 글 "
       "card_text를 고치지 말고 글자 그대로 사용자에게 보여 준다. 아래 세 도구는 값을 하나씩 따로 볼 때 쓴다. "
       if _brief else "")
    + "세 도구를 따로 부를 때의 "
    "순서는 get_commercial_district_info → get_weather_event_index → generate_store_action_plan. "
    "앞 도구가 돌려준 foot_traffic_level과 weather_score를 고치지 말고 그대로 넘긴다. "
    "status가 unavailable이면 수치를 지어내지 말고 notice를 글자 그대로 전한 뒤 다음 호출을 멈춘다. "
    "카드의 준비 줄에는 inventory_recommendations.prep_focus를, 단골 문구 초안 줄에는 promotional_copy를 "
    "고쳐 쓰지 말고 글자 그대로 옮긴다(다시 실행해도 같은 카드가 나오게 하려는 것이다). "
    "weather_score(장사온도)는 날씨 예보만으로 계산한 지수이고, 상권 수준은 반경 안 업소 수로 본 밀집 수준이다. "
    "data_mode가 demo면 '시연 자료'라고 밝힌다. 발주 수량·할인·증정은 매장이 확인한 경우에만 말한다."
)

mcp = FastMCP(SERVER_NAME, instructions=INSTRUCTIONS)

# 조회만 하는 도구다. 외부에 쓰거나 보내지 않는다.
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)

# 도구 인자: JSON 형은 여기서 엄격하게 막고(문자열 "88"·true 거부), 값의 범위와 내용은 core의 입력 모델이 검증한다.
Address = Annotated[str, Field(strict=True, description=core.ADDRESS_DESC,
                               json_schema_extra={"minLength": 2, "maxLength": 120})]
StoreType = Annotated[str, Field(strict=True, description=core.STORE_DESC,
                                 json_schema_extra={"minLength": 1, "maxLength": 30})]
WeatherScore = Annotated[int, Field(strict=True, description=core.SCORE_DESC,
                                    json_schema_extra={"minimum": 0, "maximum": 100})]
FootTraffic = Annotated[str, Field(strict=True, description=core.TRAFFIC_DESC,
                                   json_schema_extra={"enum": ["높음", "보통", "낮음"]})]


async def _run(name: str, **arguments):
    started = time.perf_counter()
    request_model, run = core.TOOLS[name]
    try:
        result = await run(core.parse(request_model, arguments))
    except ValueError:
        log.info("%s rejected %.1fms", name, (time.perf_counter() - started) * 1000)
        raise
    # 주소·업종은 로그에 남기지 않는다.
    log.info("%s %s %.1fms", name, getattr(result, "data_mode", "rule"), (time.perf_counter() - started) * 1000)
    return result


@mcp.tool(
    title="상권 정보 조회",
    annotations=READ_ONLY,
    description=(
        "매장 주소와 업종으로 상권 수준(높음·보통·낮음)과 주변 같은 업종 수를 조회한다. 브리핑의 첫 호출이다. "
        "foot_traffic_basis가 있으면 그 근거를 카드의 상권 줄에 함께 쓴다(업소 수로 정한 값을 유동인구라고 부르지 않는다). "
        "status가 unavailable이면 확인된 자료가 없다는 뜻이니 수치를 만들지 말고 notice를 전한다."
    ),
)
async def get_commercial_district_info(address: Address, store_type: StoreType) -> core.CommercialDistrictInfo:
    return await _run(core.DISTRICT, address=address, store_type=store_type)


@mcp.tool(
    title="날씨 소비지수 조회",
    annotations=READ_ONLY,
    description=(
        "매장 주소의 오늘 기상청 예보로 날씨 소비지수 weather_score(0~100)와 계산 근거(score_basis)를 돌려준다. "
        "비·눈이 예보되면 weather_condition에 오는 시각이, impact_summary에 그에 맞춘 대비 한 줄이 들어 있다. "
        "상권 조회가 성공한 뒤에 부른다. 주변 행사 자료는 지금 없어 local_events는 비어 있다"
        "(있더라도 verified가 false인 행사는 카드에 쓰지 않는다)."
    ),
)
async def get_weather_event_index(address: Address) -> core.WeatherEventIndex:
    return await _run(core.WEATHER, address=address)


@mcp.tool(
    title="오늘의 운영 계획 생성",
    annotations=READ_ONLY,
    description=(
        "업종·날씨 소비지수·상권 수준으로 개점 전 준비 행동과 단골 홍보 문구 초안을 만든다. "
        "weather_score와 foot_traffic_level은 앞의 두 도구가 돌려준 값을 그대로 넣는다. "
        "준비 행동은 소비지수 구간(70 이상 · 40 이상 · 그 아래)에 따라 달라진다. "
        "카드에는 prep_focus와 promotional_copy를 글자 그대로 옮긴다. "
        "같은 입력에는 항상 같은 결과가 나오고, 발주 수량·할인·증정은 정하지 않는다."
    ),
)
async def generate_store_action_plan(
    store_type: StoreType, weather_score: WeatherScore, foot_traffic_level: FootTraffic
) -> core.StoreActionPlan:
    return await _run(core.PLAN, store_type=store_type, weather_score=weather_score,
                      foot_traffic_level=foot_traffic_level)


class BriefingCard(core._Model):
    """get_morning_briefing_card의 응답. 카드 글은 코덱스 엔진 brief()가 만든 그대로다."""

    status: Literal["ready", "partial", "clarify"] = Field(
        description="ready = 카드 완성 · partial = 일부 자료를 확인하지 못해 안내 문장이 담김 · clarify = 주소나 업종을 되물어야 함")
    card_text: str = Field(description="사용자에게 글자 그대로 보여 줄 글. 고치거나 줄이지 않는다")
    weather_score: int | None = Field(description="카드에 쓴 날씨 소비지수(0~100). 카드가 완성되지 않았으면 null")
    data_mode: Literal["demo", "live"] = Field(description="서버가 지금 쓰는 자료: demo = 고정 시연 자료 · live = 실제 자료")
    tools_called: list[str] = Field(description="서버 안에서 실제로 실행한 조회의 이름(실행한 순서)")


# 두 인자는 빠져도 되고 null이어도 된다(둘 다 「아직 모르는 값」으로 다룬다). 업종이 빠진 문장을 빌더의 에이전트
# 카드로 돌리면 빌더 쪽 입력 검사에 store_type이 null로 들어간다(빈 문자열이 null로 바뀐 것인지 모델이 인자를 뺀 것인지는
# 화면으로 구분되지 않는다). 인자가 「꼭 있어야 하는 문자열」이면 서버에 오기 전에 실행이 통째로 실패한다
# (12-05 Playground: 「강남대로 390인데 오늘 장사 어때?」 → store_type … input_value=None 오류).
CardAddress = Annotated[str | None, Field(strict=True, json_schema_extra={"maxLength": 120},
                                          description=core.ADDRESS_DESC + ". 아직 모르면 빈 문자열")]
CardStoreType = Annotated[str | None, Field(strict=True, json_schema_extra={"maxLength": 30},
                                            description=core.STORE_DESC + ". 아직 모르면 빈 문자열")]

# 되묻는 글의 끝 줄에 있는 빈칸 표시다(코덱스 엔진 brief()가 쓰는 글자 그대로). 사용자가 빈칸을 채우지 않고 그 줄을
# 그대로 보내면 이 표시가 주소나 업종으로 넘어온다. 그대로 조회하면 「강남대로 390 · [업종]」 카드가 나오거나 엉뚱한
# 장소를 찾는다(12-05 실자료에서 확인). 표시를 지워 「아직 모르는 값」으로 다루면 같은 되묻는 글이 다시 나간다.
_BLANK_MARKS = ("[매장 주소]", "[업종]")


def _without_blank_marks(value: str) -> str:
    if not any(mark in value for mark in _BLANK_MARKS):
        return value.strip()
    for mark in _BLANK_MARKS:
        value = value.replace(mark, " ")
    return re.sub(r" {2,}", " ", value).strip()


if _brief:
    @mcp.tool(
        title="아침 브리핑 카드 한 번에 만들기",
        annotations=READ_ONLY,
        description=(
            "매장 주소와 업종으로 오늘 아침 브리핑 카드 전문을 한 번에 만든다. 서버 안에서 상권 조회 → 날씨 소비지수 → "
            "운영 계획을 차례로 실행하고, 완성한 카드 글을 card_text로 돌려준다. "
            "card_text는 고치거나 줄이거나 덧붙이지 말고 글자 그대로 사용자에게 보여 준다"
            "(다시 실행해도 같은 카드가 나오게 하려는 것이다). "
            "주소나 업종을 아직 모르면 그 값을 빈 문자열로 넣는다 — 그러면 card_text에 되물을 문장이 온다. "
            "status가 partial이면 card_text의 안내 문장을 그대로 전하고 수치를 지어내지 않는다."
        ),
    )
    async def get_morning_briefing_card(address: CardAddress = "", store_type: CardStoreType = "") -> BriefingCard:
        started = time.perf_counter()
        address, store_type = _without_blank_marks(address or ""), _without_blank_marks(store_type or "")
        if address and store_type:
            # 둘 다 있으면 다른 도구와 같은 입력 검증을 먼저 한다(틀리면 한국어 안내가 담긴 오류).
            core.parse(core.CommercialInfoRequest, {"address": address, "store_type": store_type})
        mode = "live" if core.server_mode() == "live" else "demo"
        result = await _brief(address, store_type, core.call_tool, demo=mode == "demo")
        log.info("%s %s %s %.1fms", CARD, mode, result["status"], (time.perf_counter() - started) * 1000)
        return BriefingCard(status=result["status"], card_text=result["card"], weather_score=result["score"],
                            data_mode=mode, tools_called=result["trace"])


def _security(host: str, allowed_hosts: list[str]) -> TransportSecuritySettings:
    local_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    local_origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
    if allowed_hosts:
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[*allowed_hosts, *(f"{h}:*" for h in allowed_hosts), *local_hosts],
            allowed_origins=[*(f"https://{h}" for h in allowed_hosts), *local_origins],
        )
    if host in ("127.0.0.1", "localhost", "::1"):
        return TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                         allowed_hosts=local_hosts, allowed_origins=local_origins)
    # 공개 배포에서 주소를 지정하지 않으면 플랫폼의 프록시가 Host를 정하므로 검사를 끈다.
    return TransportSecuritySettings(enable_dns_rebinding_protection=False)


def _live_keys():
    """인증키가 들어와 있는지(있다/없다만). 값은 어디에도 내보내지 않는다."""
    return {"kakao": bool(os.environ.get("KAKAO_REST_API_KEY", "").strip()),
            "data_go_kr": bool(os.environ.get("DATA_GO_KR_SERVICE_KEY", "").strip())}


async def health(request):
    return JSONResponse({
        "status": "ok",
        "name": SERVER_NAME,
        "version": SERVER_VERSION,
        "contract_version": core.CONTRACT_VERSION,
        "mcp_sdk": version("mcp"),
        "data_mode": core.server_mode(),
        "data_mode_setting": core.mode_setting(),  # live · demo = BIZPULSE_DATA_MODE에 적힌 값, auto = 키 유무로 정함
        "live_keys_present": _live_keys(),
        "tools": list(core.TOOL_NAMES),
        "card_tool": CARD if _brief else None,  # 카드 조립 엔진(bizpulse.py)이 함께 실려 있을 때만 열린다
        "endpoints": {"sse": SSE_PATH, "streamable_http": HTTP_PATH},
    })


def build_app(host: str = "127.0.0.1", allowed_hosts: list[str] | None = None) -> Starlette:
    """SSE와 Streamable HTTP를 한 앱에 싣는다. 요청마다 독립이라(stateless) 재시작·다중 인스턴스에 안전하다."""
    security = _security(host, allowed_hosts or [])
    if SDK_LINE == 1:
        mcp.settings.stateless_http = True
        mcp.settings.json_response = True
        mcp.settings.transport_security = security
        http_app, sse_app = mcp.streamable_http_app(), mcp.sse_app()
    else:
        http_app = mcp.streamable_http_app(stateless_http=True, json_response=True,
                                           transport_security=security, host=host)
        sse_app = mcp.sse_app(transport_security=security, host=host)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        async with mcp.session_manager.run():
            yield

    # 빌더의 「Git 소스 빌드」는 컨테이너 포트만 묻고 경로를 묻지 않는다(가이드 12-04). 빌더가 어느 경로로 보내든
    # 받도록 루트(/)로 온 POST도 /mcp와 같은 처리기로 넘긴다. GET /는 그대로 상태 확인이다.
    root_alias = [Route("/", endpoint=route.endpoint, methods=["POST", "DELETE"])
                  for route in http_app.routes if getattr(route, "path", None) == HTTP_PATH]
    routes = [Route("/", health), Route("/healthz", health), *root_alias, *http_app.routes, *sse_app.routes]
    return Starlette(routes=routes, lifespan=lifespan)


def _env_hosts() -> list[str]:
    return [h.strip() for h in os.environ.get("BIZPULSE_ALLOWED_HOSTS", "").split(",") if h.strip()]


def create_app() -> Starlette:
    """`uvicorn server:create_app --factory --host 0.0.0.0 --port $PORT`용."""
    return build_app(os.environ.get("BIZPULSE_HOST", "0.0.0.0"), _env_hosts())


def main() -> None:
    parser = argparse.ArgumentParser(description="장사온도 FastMCP 서버")
    parser.add_argument("--host", default=os.environ.get("BIZPULSE_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    parser.add_argument("--stdio", action="store_true", help="HTTP 대신 표준입출력으로 연다")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(name)s %(message)s")
    if args.stdio:
        mcp.run("stdio")
        return
    import uvicorn

    print(f"{SERVER_NAME} {SERVER_VERSION} · 도구 {len(core.TOOL_NAMES) + bool(_brief)}개 · "
          f"SSE http://{args.host}:{args.port}{SSE_PATH} · Streamable HTTP http://{args.host}:{args.port}{HTTP_PATH}",
          file=sys.stderr)
    uvicorn.run(build_app(args.host, _env_hosts()), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
