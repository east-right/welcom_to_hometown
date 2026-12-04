#!/usr/bin/env bash
# 새 Ubuntu 서버(EC2 / GCE)에서 한 번만 실행한다.
#   git clone <저장소> && cd welcom_to_hometown/app/deploy
#   cp .env.example .env && nano .env && chmod 600 .env
#   bash setup_server.sh
set -euo pipefail
cd "$(dirname "$0")"

[ -f .env ] || { echo "❌ .env가 없습니다. cp .env.example .env 후 값을 채우세요."; exit 1; }
grep -Eq '^WH_ADMIN_TOKEN=[^[:space:]#]+' .env || { echo "❌ .env에 WH_ADMIN_TOKEN을 채우세요."; exit 1; }

# 1) Docker 설치 (없을 때만)
if ! command -v docker >/dev/null; then
  echo "▶ Docker 설치"
  curl -fsSL https://get.docker.com | sudo sh
  sudo usermod -aG docker "$USER"
  echo "⚠️  docker 그룹 적용을 위해 한 번 로그아웃 후 다시 접속해서 이 스크립트를 다시 실행하세요."
  exit 0
fi

# 2) 메모리 2GB 인스턴스 보호용 스왑 2GB (빌드 중 메모리 부족 방지)
if ! swapon --show | grep -q /swapfile; then
  echo "▶ 스왑 2GB 생성"
  sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
  sudo mkswap /swapfile && sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

# 3) 대시보드 기본 인증 계정 (nginx)
if [ ! -f nginx/htpasswd ]; then
  read -rp "대시보드 로그인 아이디: " U
  read -rsp "대시보드 로그인 비밀번호: " P; echo
  printf '%s:%s\n' "$U" "$(openssl passwd -apr1 "$P")" > nginx/htpasswd
  chmod 644 nginx/htpasswd
fi

# 4) 첫 배포 (HTTP)
bash deploy.sh

echo
echo "✅ 설치 완료. 브라우저에서 http://<서버 공인 IP> 로 접속해 보세요."
echo "   도메인이 있으면: .env의 DOMAIN을 바꾸고 DNS A 레코드를 서버 IP로 연결한 뒤 bash enable_https.sh"
