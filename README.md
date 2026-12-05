# 장사온도 (BizPulse Agent) · MCP 서버

2026 비 마이 에이전트 공모전 출품작 《장사온도》의 MCP 서버입니다.
매장 주소와 업종을 받아 상권 · 오늘 날씨 · 개점 전 준비를 한 장의 아침 브리핑 카드로 돌려줍니다.

## 빌더에 등록할 때 (MCP Server → Git 소스 빌드)

| 칸 | 값 |
|---|---|
| Dockerfile 경로 | `Dockerfile` |
| 컨테이너 포트 | `8000` |
| 시크릿 | `KAKAO_REST_API_KEY` · `DATA_GO_KR_SERVICE_KEY` |
| 환경 변수 | `BIZPULSE_DATA_MODE` = `live` |

- 접속 방식: Streamable HTTP · 경로 `/mcp` (루트 `/`로 보내도 같은 답) · 상태 확인 `GET /healthz`
- 인증키는 이 저장소에 없습니다. 시크릿 칸에만 넣습니다.

## 도구

| 이름 | 하는 일 |
|---|---|
| `get_morning_briefing_card` | 주소 · 업종으로 카드 전문을 한 번에 만든다(서버가 아래 세 조회를 차례로 실행) |
| `get_commercial_district_info` | 상권 수준과 주변 같은 업종 수 |
| `get_weather_event_index` | 오늘 예보로 계산한 날씨 소비지수(0~100) |
| `generate_store_action_plan` | 개점 전 준비 행동과 단골 문구 초안 |

## 자료 출처

카카오 로컬 API(주소 → 좌표) · 소상공인시장진흥공단 상가(상권)정보 · 기상청 단기예보.
외부에 쓰거나 보내는 기능은 없습니다(조회 전용).
