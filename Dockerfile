# 장사온도 FastMCP 서버 배포용. Be My Agent Builder의 「Git 소스 빌드」에서 빌드된다(12-05 첫 릴리즈에서 확인).
# 포트는 플랫폼이 주는 PORT 환경변수를 따른다(없으면 8000).
FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONUTF8=1
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
# bizpulse.py는 코덱스의 카드 조립 엔진(02_오픈AI_ASTRA62_로직엔진/bizpulse.py)을 그대로 복사한 것이다.
# make_builder_repo.py가 올릴 폴더를 만들 때 함께 넣는다. 이 파일이 있어야 카드 도구가 열린다.
COPY bizpulse_tools.py live_sources.py server.py bizpulse.py ./
EXPOSE 8000
CMD ["python", "server.py", "--host", "0.0.0.0"]
