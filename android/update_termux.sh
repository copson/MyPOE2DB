#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

WITH_POB2=0
AUTO_RESTART=0
for arg in "$@"; do
  case "${arg}" in
    --with-pob2) WITH_POB2=1 ;;
    --restart) AUTO_RESTART=1 ;;
  esac
done

REPO_RAW="https://raw.githubusercontent.com/copson/MyPOE2DB/main"
APP_HOME="${HOME}/poe2brain-tablet"
SRC_DIR=""

echo "[1/4] 更新平板介面與 MyPOE2DB 腳本..."
if [ -d "${HOME}/MyPOE2DB/.git" ]; then
  git -C "${HOME}/MyPOE2DB" pull --ff-only
  SRC_DIR="${HOME}/MyPOE2DB"
else
  mkdir -p "${APP_HOME}/static" "${APP_HOME}/android"
  curl -fsSL "${REPO_RAW}/app.py" -o "${APP_HOME}/app.py"
  curl -fsSL "${REPO_RAW}/agent_bridge.py" -o "${APP_HOME}/agent_bridge.py"
  curl -fsSL "${REPO_RAW}/requirements.txt" -o "${APP_HOME}/requirements.txt"
  curl -fsSL "${REPO_RAW}/static/index.html" -o "${APP_HOME}/static/index.html"
  curl -fsSL "${REPO_RAW}/android/update_termux.sh" -o "${APP_HOME}/android/update_termux.sh"
  tr -d '\r' < "${APP_HOME}/android/update_termux.sh" > "${HOME}/update-poe2brain.sh"
  chmod +x "${APP_HOME}/android/update_termux.sh" "${HOME}/update-poe2brain.sh"
  SRC_DIR="${APP_HOME}"
fi

if [ -f "${SRC_DIR}/android/update_termux.sh" ]; then
  tr -d '\r' < "${SRC_DIR}/android/update_termux.sh" > "${HOME}/update-poe2brain.sh"
  chmod +x "${HOME}/update-poe2brain.sh"
  mkdir -p "${HOME}/.shortcuts"
  cp -f "${HOME}/update-poe2brain.sh" "${HOME}/.shortcuts/Update-PoE2Brain.sh"
  chmod +x "${HOME}/.shortcuts/Update-PoE2Brain.sh"
fi
if command -v termux-fix-shebang >/dev/null 2>&1; then
  termux-fix-shebang "${HOME}/start-poe2brain.sh" "${HOME}/update-poe2brain.sh" "${HOME}/.shortcuts/"*.sh 2>/dev/null || true
fi

echo "[2/4] 更新 Ubuntu 容器內的 poe2brain 上游核心與資料庫..."
proot-distro login ubuntu --bind "${SRC_DIR}:/mnt/poe2src" -- bash -c '
  set -euo pipefail
  TARGET_DIR="/root/poe2brain-tablet"
  POE2_REPO="/root/poe2brain"
  mkdir -p "${TARGET_DIR}/static"
  cp -f /mnt/poe2src/app.py "${TARGET_DIR}/app.py"
  cp -f /mnt/poe2src/agent_bridge.py "${TARGET_DIR}/agent_bridge.py"
  cp -f /mnt/poe2src/requirements.txt "${TARGET_DIR}/requirements.txt"
  cp -f /mnt/poe2src/static/index.html "${TARGET_DIR}/static/index.html"

  if [ -d "${POE2_REPO}/.git" ]; then
    git -C "${POE2_REPO}" pull --ff-only
  else
    git clone --depth 1 https://github.com/lifan-builds/poe2brain.git "${POE2_REPO}"
  fi

  "${TARGET_DIR}/.venv/bin/pip" install --no-cache-dir -e "${POE2_REPO}"
  "${TARGET_DIR}/.venv/bin/pip" install --no-cache-dir -r "${TARGET_DIR}/requirements.txt"

  if [ "$1" = "1" ]; then
    export POE2BRAIN_CACHE_DIR="/root/.cache/poe2brain"
    bash "${POE2_REPO}/scripts/bootstrap_pob2.sh"
  fi

  cd "${TARGET_DIR}"
  "${TARGET_DIR}/.venv/bin/python" -c "import app, agent_bridge; from poe2brain import __version__; print(\"✅ 更新成功：poe2brain\", __version__)"
' -- "${WITH_POB2}"

echo "[3/4] 停止舊的網頁服務程序..."
pkill -f "uvicorn app:app" || true

if [ "${AUTO_RESTART}" -eq 1 ]; then
  echo "[4/4] 自動重新啟動服務..."
  exec bash "${HOME}/start-poe2brain.sh"
else
  echo "[4/4] 全部更新完成！"
  echo "👉 請執行啟動服務： bash ~/start-poe2brain.sh"
fi
