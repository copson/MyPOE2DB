#!/usr/bin/env bash
set -euo pipefail

SKIP_POB2=0
for arg in "$@"; do
  if [ "${arg}" = "--skip-pob2" ]; then
    SKIP_POB2=1
  fi
done

APP_DIR="/root/poe2brain-tablet"
POE2_REPO="/root/poe2brain"
VENV_DIR="${APP_DIR}/.venv"

export DEBIAN_FRONTEND=noninteractive
export POE2BRAIN_CACHE_DIR="/root/.cache/poe2brain"
export POE2BRAIN_REALM="${POE2BRAIN_REALM:-international}"

echo "[1/5] 安裝 Ubuntu 系統套件 (Python / Git / 編譯工具)..."
apt-get update -y
apt-get install -y --no-install-recommends \
  python3 \
  python3-venv \
  python3-pip \
  git \
  curl \
  build-essential \
  zlib1g-dev \
  ca-certificates

echo "[2/5] 檢查 Python 3.12+ 虛擬環境..."
if python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)'; then
  if [ ! -d "${VENV_DIR}" ]; then
    python3 -m venv "${VENV_DIR}"
  fi
else
  echo "Ubuntu 預設 Python 版本低於 3.12，改用 uv 安裝 Python 3.12..."
  if ! command -v uv >/dev/null 2>&1 && [ ! -x "/root/.local/bin/uv" ]; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
  fi
  UV_BIN="$(command -v uv || echo /root/.local/bin/uv)"
  "${UV_BIN}" venv --python 3.12 "${VENV_DIR}"
fi

PIP_BIN="${VENV_DIR}/bin/pip"
PY_BIN="${VENV_DIR}/bin/python"

echo "[3/5] 取得或更新 lifan-builds/poe2brain..."
if [ -d "${POE2_REPO}/.git" ]; then
  git -C "${POE2_REPO}" pull --ff-only || true
else
  git clone --depth 1 https://github.com/lifan-builds/poe2brain.git "${POE2_REPO}"
fi

echo "[4/5] 安裝 poe2brain 與平板工作台 Python 依賴..."
"${PIP_BIN}" install --upgrade pip
"${PIP_BIN}" install --no-cache-dir -e "${POE2_REPO}"
"${PIP_BIN}" install --no-cache-dir -r "${APP_DIR}/requirements.txt"

if [ "${SKIP_POB2}" -eq 0 ]; then
  echo "[5/5] 編譯無頭 LuaJIT PoB2（首次約需 1–3 分鐘）..."
  mkdir -p "${POE2BRAIN_CACHE_DIR}"
  if bash "${POE2_REPO}/scripts/bootstrap_pob2.sh"; then
    echo "無頭 PoB2 編譯與驗證完成！"
  else
    echo "⚠️ 警告：此裝置編譯無頭 PoB2 失敗，將略過 PoB2；做裝精算、機制查詢、正則與 AI 繁中問答仍可 100% 正常使用。"
  fi
else
  echo "[5/5] 已依 --skip-pob2 參數略過 PoB2 編譯。"
fi

echo "執行快速載入檢查..."
cd "${APP_DIR}"
"${PY_BIN}" -c "import app, agent_bridge; print('poe2brain-tablet ready')"
