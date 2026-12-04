#!/usr/bin/env bash
# 코드를 바꿀 때마다 서버에서 실행한다:  bash deploy.sh
# git pull → 커밋 해시를 이미지에 넣어 빌드 → 재시작 → /healthz의 revision으로 새 코드가 떴는지 확인
set -euo pipefail
cd "$(dirname "$0")"

git pull --ff-only
export WH_BUILD_SHA=$(git rev-parse --short HEAD)
echo "▶ 배포: $WH_BUILD_SHA"

docker compose build app
docker compose up -d
docker image prune -f >/dev/null

# 새 버전이 실제로 떴는지 확인 (최대 60초)
for i in $(seq 1 30); do
  REV=$(docker compose exec -T app python -c \
    "import urllib.request,json;print(json.load(urllib.request.urlopen('http://localhost:8080/healthz'))['revision'])" \
    2>/dev/null || true)
  if [ "$REV" = "$WH_BUILD_SHA" ]; then
    echo "✅ 배포 확인: revision=$REV"
    exit 0
  fi
  sleep 2
done
echo "❌ 60초 안에 새 버전($WH_BUILD_SHA)이 확인되지 않았습니다. 로그:"
docker compose logs --tail=50 app
exit 1
