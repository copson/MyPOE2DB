#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

ARCH="$(uname -m || true)"
if [ "${ARCH}" != "aarch64" ] && [ "${ARCH}" != "arm64" ]; then
  echo "⚠️ 偵測到裝置架構為 ${ARCH}（非 aarch64/arm64），部分套件或 LuaJIT 編譯可能不相容。"
fi

if ! command -v pkg >/dev/null 2>&1; then
  echo "❌ 找不到 Termux 的 pkg 指令，請確認你是在 Android Termux App 中執行此腳本。"
  exit 1
fi

echo "[1/5] 更新 Termux 並安裝 proot-distro..."
pkg update -y
pkg install -y proot-distro unzip

if ! proot-distro login ubuntu -- true >/dev/null 2>&1; then
  echo "[2/5] 安裝 Ubuntu 容器（proot-distro）..."
  proot-distro install ubuntu
else
  echo "[2/5] 已偵測到 Ubuntu 容器，跳過下載。"
fi

echo "[3/5] 掛載專案目錄並複製 poe2brain 平板工作台檔案至 Ubuntu..."
echo "[4/5] 進入 Ubuntu 安裝 Python 套件與 poe2brain..."
proot-distro login ubuntu --bind "${PROJECT_DIR}:/mnt/poe2src" -- bash -c '
  set -euo pipefail
  TARGET_DIR="/root/poe2brain-tablet"
  mkdir -p "${TARGET_DIR}/static"
  cp -f /mnt/poe2src/app.py "${TARGET_DIR}/app.py"
  cp -f /mnt/poe2src/agent_bridge.py "${TARGET_DIR}/agent_bridge.py"
  cp -f /mnt/poe2src/requirements.txt "${TARGET_DIR}/requirements.txt"
  cp -f /mnt/poe2src/static/index.html "${TARGET_DIR}/static/index.html"
  tr -d "\r" < /mnt/poe2src/android/setup_ubuntu.sh > "${TARGET_DIR}/setup_ubuntu.sh"
  chmod +x "${TARGET_DIR}/setup_ubuntu.sh"
  exec bash "${TARGET_DIR}/setup_ubuntu.sh" "$@"
' -- "$@"

ENV_FILE="${HOME}/.poe2brain.env"
if [ ! -f "${ENV_FILE}" ]; then
  cat > "${ENV_FILE}" <<'EOF'
# 設定你想要使用的模型 API Key（取消註解其中一組即可，不用填也能用免 Key 工具箱）
# GEMINI_API_KEY=你的_Gemini_API_Key
# GEMINI_MODEL=gemini-3.8-flash

# 若改用 OpenAI / DeepSeek / OpenRouter 等相容 API：
# OPENAI_API_KEY=你的_API_Key
# OPENAI_BASE_URL=https://api.deepseek.com/v1
# OPENAI_MODEL=deepseek-chat

POE2BRAIN_REALM=international
EOF
  echo "已建立環境變數範本：${ENV_FILE}"
fi

START_SCRIPT="${HOME}/start-poe2brain.sh"
cat > "${START_SCRIPT}" <<'EOF'
#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

HOST="127.0.0.1"
for arg in "$@"; do
  if [ "${arg}" = "--lan" ]; then
    HOST="0.0.0.0"
  fi
done

if command -v termux-wake-lock >/dev/null 2>&1; then
  termux-wake-lock || true
fi

echo "=================================================="
echo "🧠 PoE2Brain 繁中平板工作台啟動中..."
echo "👉 請打開平板瀏覽器前往： http://127.0.0.1:7860"
if [ "${HOST}" = "0.0.0.0" ]; then
  echo "🌐 已開啟區網模式 (--lan)，同 Wi-Fi 裝置亦可連線 port 7860"
fi
echo "⏹️  要停止服務請回到 Termux 按 Ctrl+C"
echo "=================================================="

exec proot-distro login ubuntu --bind "${HOME}:/mnt/termux_home" -- bash -c '
  set -euo pipefail
  TARGET_DIR="/root/poe2brain-tablet"
  if [ -f /mnt/termux_home/.poe2brain.env ]; then
    tr -d "\r" < /mnt/termux_home/.poe2brain.env > "${TARGET_DIR}/.env"
    set -a
    source "${TARGET_DIR}/.env"
    set +a
  fi
  export POE2BRAIN_CACHE_DIR=/root/.cache/poe2brain
  cd "${TARGET_DIR}"
  exec .venv/bin/uvicorn app:app --host "$1" --port 7860
' -- "${HOST}"
EOF
chmod +x "${START_SCRIPT}"

mkdir -p "${HOME}/.shortcuts"
cp -f "${START_SCRIPT}" "${HOME}/.shortcuts/PoE2Brain.sh"
chmod +x "${HOME}/.shortcuts/PoE2Brain.sh"

UPDATE_SCRIPT="${HOME}/update-poe2brain.sh"
if [ -f "${SCRIPT_DIR}/update_termux.sh" ]; then
  tr -d '\r' < "${SCRIPT_DIR}/update_termux.sh" > "${UPDATE_SCRIPT}"
  chmod +x "${UPDATE_SCRIPT}"
  cp -f "${UPDATE_SCRIPT}" "${HOME}/.shortcuts/Update-PoE2Brain.sh"
  chmod +x "${HOME}/.shortcuts/Update-PoE2Brain.sh"
fi
if command -v termux-fix-shebang >/dev/null 2>&1; then
  termux-fix-shebang "${START_SCRIPT}" "${HOME}/.shortcuts/PoE2Brain.sh" "${UPDATE_SCRIPT}" "${HOME}/.shortcuts/Update-PoE2Brain.sh" 2>/dev/null || true
fi

echo "[5/5] 安裝完成！"
echo "1) （選填）編輯 API Key： nano ~/.poe2brain.env"
echo "2) 啟動服務：            bash ~/start-poe2brain.sh"
echo "3) 打開平板瀏覽器連線：  http://127.0.0.1:7860"
echo "4) 日後一鍵更新：        bash ~/update-poe2brain.sh"
