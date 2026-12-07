#!/usr/bin/env bash
# 코드를 바꿀 때마다 서버에서 실행한다:  bash deploy.sh   (CI/CD도 이 스크립트를 부른다)
# git pull → 지금 떠 있는 이미지를 롤백용으로 보관 → 커밋 해시를 넣어 빌드 → 재시작
# → /healthz의 revision으로 새 코드가 떴는지 확인 → 실패하면 이전 이미지로 자동 롤백
#
# 롤백을 넣은 이유: 배포 훈련에서 일부러 깨진 버전을 올렸더니 이 스크립트는 실패를
# '알리기만' 하고 깨진 버전이 그대로 떠 있었다(헬스체크 115초 연속 실패, 직접 되돌릴
# 때까지 서비스 중단). 이제는 확인에 실패하면 직전 이미지로 되돌리고 실패(exit 1)로 끝낸다.
set -euo pipefail
cd "$(dirname "$0")"
HEALTH_WAIT_SEC=${HEALTH_WAIT_SEC:-60}

health_rev() {
  docker compose exec -T app python -c \
    "import urllib.request,json;print(json.load(urllib.request.urlopen('http://localhost:8080/healthz'))['revision'])" \
    2>/dev/null || true
}
wait_rev() {  # wait_rev <기대 revision> → 성공 0 / 시간 초과 1
  for _ in $(seq 1 $((HEALTH_WAIT_SEC / 2))); do
    [ "$(health_rev)" = "$1" ] && return 0
    sleep 2
  done
  return 1
}

git pull --ff-only
export WH_BUILD_SHA=$(git rev-parse --short HEAD)
# 커밋 안 된 수정이 섞인 빌드는 표시한다 (서버에서 직접 고친 코드가 몰래 배포되는 것 방지)
git diff --quiet HEAD -- .. || WH_BUILD_SHA="${WH_BUILD_SHA}-dirty"
echo "▶ 배포: $WH_BUILD_SHA"

# 롤백 준비: 지금 떠 있는 컨테이너의 이미지와 revision을 기억해 둔다 (첫 배포면 없음)
CID=$(docker compose ps -q app 2>/dev/null || true)
PREV_REV=""
if [ -n "$CID" ]; then
  IMG=$(docker inspect --format '{{.Config.Image}}' "$CID")
  docker tag "$(docker inspect --format '{{.Image}}' "$CID")" "${IMG%%:*}:rollback"
  PREV_REV=$(health_rev)
  echo "  롤백 대비: 현재 revision=${PREV_REV:-?} 이미지를 ${IMG%%:*}:rollback 으로 보관"
fi

T0=$(date +%s)
docker compose build app
docker compose up -d app

if wait_rev "$WH_BUILD_SHA"; then
  echo "✅ 배포 확인: revision=$WH_BUILD_SHA ($(( $(date +%s) - T0 ))초)"
  docker image prune -f >/dev/null
  exit 0
fi

echo "❌ ${HEALTH_WAIT_SEC}초 안에 새 버전($WH_BUILD_SHA)이 확인되지 않았습니다. 로그:"
docker compose logs --tail=40 app || true
if [ -z "$PREV_REV" ]; then
  echo "⚠️ 이전 버전이 없어 롤백할 수 없습니다 (첫 배포)."
  exit 1
fi

echo "↩️ 이전 버전($PREV_REV)으로 롤백합니다"
R0=$(date +%s)
docker tag "${IMG%%:*}:rollback" "$IMG"
docker compose up -d --no-build --force-recreate app
if wait_rev "$PREV_REV"; then
  echo "↩️ 롤백 완료: revision=$PREV_REV (롤백 $(( $(date +%s) - R0 ))초, 배포 시작부터 $(( $(date +%s) - T0 ))초)"
else
  echo "🚨 롤백 후에도 확인 실패 — 직접 확인이 필요합니다: docker compose logs app"
fi
exit 1   # 배포 자체는 실패 → CI도 실패로 표시되어 알 수 있다
