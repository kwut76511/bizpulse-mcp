"""장사온도 빌더 프롬프트의 로컬 대조용 체인. 기본값은 실서비스 모드다."""
import asyncio
import re
import time
from datetime import datetime, timezone, timedelta

KST = timezone(timedelta(hours=9))
STREET = re.compile(r"(?:[가-힣]+(?:특별자치시|특별시|광역시|시|군|구)\s+)*[가-힣0-9·.]+(?:대로|로|길)\s*\d+(?:-\d+)?")
STORE = re.compile(r"디저트\s*카페|일반음식점|베이커리|이자카야|편의점|꽃집|서점|카페|빵집|한식당|분식집|식당|한식")
DEMO_ADDRESSES = {"판교역로166", "분당구판교역로166", "성남시분당구판교역로166", "경기도성남시분당구판교역로166"}


def extract_slots(message):
    """로컬 시연용 도로명·업종 인식."""
    addresses = list(STREET.finditer(message))
    rest = STREET.sub(" ", message)
    stores = {s.group(0) for s in STORE.finditer(rest)}
    address = addresses[0].group() if len(addresses) == 1 else None
    return address, next(iter(stores)) if len(stores) == 1 else None


def source_label(data, address, *, today=False):
    """실제 커넥터가 확인한 원천·자료 기준시각·대상 주소로만 실서비스 결과를 허용한다."""
    if data.get("data_mode") not in ("live", "cache"):
        return None
    if str(data.get("address", "")).split() != address.split() or not data.get("data_source"):
        return None
    try:
        stamp = datetime.fromisoformat(data["as_of"])
        if stamp.tzinfo is None or stamp > datetime.now(KST):
            return None
        if today and data.get("for_date") != datetime.now(KST).date().isoformat():
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return f"{data['data_source']} {stamp.astimezone(KST):%m/%d %H:%M} KST"


def consume_late_result(task):
    if not task.cancelled():
        task.exception()


async def brief(address, store_type, call_tool, *, demo=False, budget_s=4.5):
    """call_tool(name, arguments)는 비동기 MCP 호출 어댑터. 외부 쓰기는 이 함수 밖에서 한다."""
    address = (address or "").strip()
    store_type = (store_type or "").strip()
    trace = []
    def result(status, card, score=None):
        return {"status": status, "card": card, "score": score, "trace": trace.copy()}

    if not address or not store_type:
        if address:
            question = "사장님, 운영하시는 업종을 알려주시겠어요?"
        elif store_type:
            question = "사장님, 매장 주소를 알려주시겠어요?"
        else:
            question = "사장님, 브리핑을 받으려면 매장 주소와 업종이 필요해요."
        template = f"{address or '[매장 주소]'} {store_type or '[업종]'}"
        return result("clarify", f"{question} 아래 빈칸을 채워 주소와 업종을 한 문장으로 보내 주세요.\n{template}")
    deadline = time.monotonic() + min(4.5, max(0, budget_s))

    async def call(name, args):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        trace.append(name)
        task = asyncio.create_task(call_tool(name, args))
        try:
            done, _ = await asyncio.wait({task}, timeout=remaining)
            if not done:
                raise TimeoutError
            data = task.result()
        finally:
            if not task.done():
                # 카드 응답은 원격 조회의 취소 확인을 기다리지 않는다.
                task.add_done_callback(consume_late_result)
                task.cancel()
        if not isinstance(data, dict) or data.get("status") not in ("success", "unavailable"):
            raise ValueError("도구 결과 미확인")
        return data

    title = f"[장사온도 브리핑 카드] {address} · {store_type}"
    def partial(issue):
        return result("partial", f"{title}\n{issue}\n지금 할 일 · 개점 전 현재 재고와 전날 같은 시간 판매량을 확인하세요.")

    try:
        district = await call("get_commercial_district_info", {"address": address, "store_type": store_type})
        if district["status"] == "unavailable":
            notice = district.get("notice")
            if (district.get("reason") in ("address_not_found", "ambiguous_address")
                    and district.get("address") == address and district.get("store_type") == store_type
                    and isinstance(notice, str) and notice.strip()):
                return result("partial", f"{title}\n{notice}")
            return partial("이 매장의 상권 자료와 기준 시각을 확인하지 못했습니다.")
        if demo:
            if "".join(address.split()) not in DEMO_ADDRESSES or store_type != "카페":
                return partial("이 시연 자료는 판교역로 166 카페에만 제공됩니다.")
        area_source = source_label(district, address)
        if not demo and (not area_source or district.get("store_type") != store_type):
            return partial("이 매장의 상권 자료와 기준 시각을 확인하지 못했습니다.")
        traffic = district.get("foot_traffic_level")
        if not isinstance(traffic, str) or not traffic.strip():
            return partial("이 매장의 상권 지표를 확인하지 못했습니다.")

        weather = await call("get_weather_event_index", {"address": address})
        if weather["status"] != "success":
            return partial("이 주소의 오늘 예보와 기준 시각을 확인하지 못했습니다.")
        weather_source = source_label(weather, address, today=True)
        score = weather.get("weather_score")
        if type(score) is not int or not 0 <= score <= 100:
            return partial("날씨 소비지수를 확인하지 못했습니다.")
        if not demo and not weather_source:
            return partial("이 주소의 오늘 예보와 기준 시각을 확인하지 못했습니다.")
        plan = await call("generate_store_action_plan", {
            "store_type": store_type, "weather_score": score, "foot_traffic_level": traffic,
        })
        inventory = plan.get("inventory_recommendations")
        if plan["status"] != "success" or not isinstance(inventory, dict):
            return partial("운영 계획에서 준비할 행동을 확인하지 못했습니다.")
        prep = inventory.get("prep_focus")
        if not isinstance(prep, str) or not prep.strip():
            return partial("운영 계획에서 준비할 행동을 확인하지 못했습니다.")
    except (TimeoutError, OSError, ValueError, RuntimeError):
        return partial("상권·예보·운영 계획 중 일부를 제시간에 확인하지 못했습니다.")

    peak = district.get("peak_hours") or "집계 없음"
    basis = district.get("foot_traffic_basis")
    if not demo and isinstance(basis, str) and basis.strip():
        area_line = f"상권 · 수준 {traffic} | 피크 {peak}\n산정 근거 · {basis.strip()}"
    else:
        indicator = "유동" if demo else "상권 지표"
        area_line = f"상권 · 피크 {peak} | {indicator} {traffic}"
    condition = weather.get("weather_condition") or "상세 예보 미제공"
    source = "패키지 고정 시연 자료 · 관측 시각 미제공" if demo else f"{area_source} / {weather_source}"
    if demo:
        prep = "첫 피크 전 핫음료 컵을 꺼내고, 우유는 전날 판매량과 남은 재고부터 대조하세요."
        promo = "출근길에 따뜻한 커피 한 잔 어떠세요?"
    else:
        promo = plan.get("promotional_copy")
        if not isinstance(promo, str) or not promo.strip():
            return partial("운영 계획에서 단골 문구 초안을 확인하지 못했습니다.")
    impact = weather.get("impact_summary")
    weather_lines = [f"날씨 · {condition}"]
    if isinstance(impact, str) and impact.strip():
        weather_lines.append(f"날씨 대비 · {impact}")
    card = "\n".join((
        f"{title} {'· 시연 ' if demo else '· '}장사온도 {score}도 (날씨 지수/100)",
        area_line,
        *weather_lines, f"준비 · {prep}", f"단골 문구 초안 · “{promo}”",
        f"자료 · {source}",
    ))
    ready = result("ready", card, score)
    if not demo:
        ready["source_modes"] = {"district": district["data_mode"], "weather": weather["data_mode"]}
    return ready

