#!/usr/bin/env bash
# 도메인 DNS를 서버 IP로 연결한 뒤 한 번 실행한다:  bash enable_https.sh you@example.com
set -euo pipefail
cd "$(dirname "$0")"
EMAIL=${1:?"사용법: bash enable_https.sh <이메일>"}
DOMAIN=$(grep '^DOMAIN=' .env | cut -d= -f2 | awk '{print $1}')
[ -n "$DOMAIN" ] && [ "$DOMAIN" != "_" ] || { echo "❌ .env의 DOMAIN을 먼저 채우세요."; exit 1; }

echo "▶ $DOMAIN 인증서 발급 (HTTP 모드 nginx가 떠 있어야 함)"
docker compose run --rm certbot certonly --webroot -w /var/www/certbot \
  -d "$DOMAIN" --email "$EMAIL" --agree-tos -n

sed -i 's/^NGINX_MODE=.*/NGINX_MODE=https/' .env
docker compose up -d --force-recreate nginx

# 자동 갱신: 매일 새벽 4시에 시도, 갱신되면 nginx 리로드
CRON="0 4 * * * cd $(pwd) && docker compose run --rm certbot renew -q && docker compose exec nginx nginx -s reload"
( crontab -l 2>/dev/null | grep -v 'certbot renew' ; echo "$CRON" ) | crontab -
echo "✅ https://$DOMAIN 활성화. 인증서 자동 갱신 cron 등록 완료."
