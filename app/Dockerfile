FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    WH_TOOL_FILE_DIR=/tmp/tool_file \
    WH_OPS_DB=/data/ops.db \
    WH_CACHE_DB=/data/cache.db \
    WH_AGENT_BACKEND=gemini \
    WH_LLM_BACKEND=gemini

WORKDIR /app
RUN mkdir -p /data   # 운영 기록 SQLite. docker-compose가 볼륨을 붙여 재배포해도 유지된다
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY wh_poc ./wh_poc
COPY web ./web
COPY ops_web ./ops_web
COPY api.py ops.py guard.py ./

# 배포 스크립트가 git 커밋 해시를 넣는다 → /healthz의 revision으로 "새 코드가 떴는지" 확인
ARG WH_BUILD_SHA=dev
ENV WH_BUILD_SHA=${WH_BUILD_SHA}

# 세션이 프로세스 메모리에 있어 워커는 1개.
CMD exec uvicorn api:app --host 0.0.0.0 --port ${PORT:-8080} --workers 1
