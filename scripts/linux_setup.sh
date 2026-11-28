#!/usr/bin/env bash
# Ubuntu 24.04 서버 기본 세팅 (여러 번 실행해도 됨) — sudo 권한 사용자로 실행
#   bash linux_setup.sh [브랜치, 기본 api-migration]
# 하는 일: 패키지 갱신·자동 보안 업데이트, 시간대 Asia/Seoul, 방화벽(들어오는 연결은 SSH만),
#         mume 사용자, 저장소 받기, 파이썬 가상환경·의존성 설치.
# 앱키는 여기서 넣지 않는다 — /home/mume/mume-agent/.env 에 사용자가 직접 (권한 600).
set -euo pipefail

BRANCH="${1:-api-migration}"
REPO="https://github.com/Yeomang/mume-agent.git"
APP_USER="mume"
APP_DIR="/home/${APP_USER}/mume-agent"

echo "== 패키지 갱신"
sudo apt-get update -y
sudo DEBIAN_FRONTEND=noninteractive apt-get upgrade -y
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y python3 python3-venv python3-pip git ufw unattended-upgrades
sudo dpkg-reconfigure -f noninteractive unattended-upgrades

echo "== 시간대·시계 동기화"
sudo timedatectl set-timezone Asia/Seoul
sudo timedatectl set-ntp true

echo "== 방화벽: 들어오는 연결은 SSH만 (에이전트는 밖으로 나가는 연결만 씀)"
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow OpenSSH
sudo ufw --force enable

echo "== 실행 사용자 ${APP_USER}"
id "${APP_USER}" >/dev/null 2>&1 || sudo adduser --disabled-password --gecos "" "${APP_USER}"

echo "== 저장소 (${BRANCH})"
if [ -d "${APP_DIR}/.git" ]; then
  sudo -u "${APP_USER}" git -C "${APP_DIR}" fetch --quiet origin
  sudo -u "${APP_USER}" git -C "${APP_DIR}" checkout --quiet "${BRANCH}"
  sudo -u "${APP_USER}" git -C "${APP_DIR}" pull --quiet --ff-only origin "${BRANCH}"
else
  sudo -u "${APP_USER}" git clone --quiet --branch "${BRANCH}" "${REPO}" "${APP_DIR}"
fi

echo "== 파이썬 가상환경·의존성"
sudo -u "${APP_USER}" python3 -m venv "${APP_DIR}/.venv"
sudo -u "${APP_USER}" "${APP_DIR}/.venv/bin/pip" install --quiet --upgrade pip
sudo -u "${APP_USER}" "${APP_DIR}/.venv/bin/pip" install --quiet -r "${APP_DIR}/requirements.txt"

echo "== .env 권한"
sudo -u "${APP_USER}" touch "${APP_DIR}/.env"
sudo chmod 600 "${APP_DIR}/.env"

echo "== 완료: $(lsb_release -ds) / $(python3 --version) / $(date '+%F %T %Z')"
free -m | awk 'NR==2{print "메모리 사용 " $3 "MB / " $2 "MB"}'
sudo ufw status | head -5
