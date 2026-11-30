---
title: PoE2Brain 繁中平板助手 (0.5.5)
emoji: 🧠
colorFrom: yellow
colorTo: red
sdk: docker
app_port: 7860
license: gpl-3.0
pinned: false
---

# PoE2Brain 繁中平板工作台（Path of Exile 2 Patch 0.5.5）

專為 **PS5 / 家用主機玩家拿平板查詢** 打造的 **Private Hugging Face Docker Space**，完整整合 [`lifan-builds/poe2brain`](https://github.com/lifan-builds/poe2brain)：

- ✅ **完整 48 個 `poe2brain` MCP 工具 + 無頭 LuaJIT PoB2**：做裝期望成本（`p50` / `p80` / `p95`）、自己做 vs 直接買、PoB2 去水審計、黑馬 BD 搜尋、50 字引路石正則、過濾器檢查一次到位。
- ✅ **原生支援繁體中文（`zh-TW`）**：AI 回答一律用繁體中文；免 Key 工具箱也內建 OpenCC 繁轉簡自動正規化，解決線上版輸入繁體中文查無結果的問題。
- ✅ **雙模型支援**：可透過 Hugging Face Secrets 自動接入 **Gemini**（`gemini-3.8-flash` / Interactions API）或 **OpenAI 相容 API**（GPT / DeepSeek / OpenRouter）。
- ✅ **免 Key 工具箱**：就算尚未填寫 API Key，也可直接進行繁中機制查詢、底材 T1 詞綴檢視、50 字引路石正則與 PoB2 去水審計。

---

## 部署步驟（約 5 分鐘完成）

### 1. 建立 Private Docker Space
1. 登入 Hugging Face 後打開 <https://huggingface.co/new-space>。
2. **Space name**：自訂（例如 `poe2brain-tablet`）。
3. **Select the Space SDK**：選擇 **Docker** → **Blank**。
4. **Visibility**：強烈建議選擇 **Private**（僅登入你的 HF 帳號才能開啟，最安全）。
5. **Space hardware**：免費版 **CPU basic (2 vCPU · 16 GB RAM)** 即可順暢執行。

### 2. 上傳或推送這包檔案
你可以直接在 Space 頁面的 **Files → Add file → Upload files** 把這個資料夾內的檔案（`README.md`、`Dockerfile`、`requirements.txt`、`app.py`、`agent_bridge.py`、`static/`）拖曳上傳；或用 Git 推送：

```bash
git clone https://huggingface.co/spaces/<你的帳號>/<你的Space名稱>
# 將本資料夾內容複製進去後
git add .
git commit -m "Deploy poe2brain tablet workbench"
git push
```

> 首次建置 Docker 映像會編譯 LuaJIT 2.1 與拉取 PathOfBuilding-PoE2，約需 **3～5 分鐘**，之後啟動就會直接就緒。

### 3. 設定 API Key（Space Secrets）
進入該 Space 的 **Settings → Variables and secrets → New secret**，依你選用的模型擇一設定即可：

#### 選項 A：使用 Google Gemini（推薦，Google AI Studio 有免費額度）
- `GEMINI_API_KEY`：`你的 Gemini API Key`
- （選填 Variable）`GEMINI_MODEL`：預設為 `gemini-3.8-flash`（也可改用 `gemini-3.5-flash-lite` 或 `gemini-3.1-pro-preview`）

#### 選項 B：使用 OpenAI / DeepSeek / OpenRouter 等相容 API
- `OPENAI_API_KEY`：`你的 API Key`
- （選填 Variable）`OPENAI_BASE_URL`：例如 DeepSeek 為 `https://api.deepseek.com/v1`
- （選填 Variable）`OPENAI_MODEL`：例如 `gpt-4o-mini` 或 `deepseek-chat`

#### 其他選填 Variable
- `LLM_PROVIDER`：`gemini` 或 `openai`（兩邊都有設 Key 時指定預設優先哪一個）
- `POE2BRAIN_REALM`：`international`（國際服，預設）或 `cn`（國服）

### 4. 在平板上使用
1. 用 iPad Safari 或 Android Chrome 登入你的 Hugging Face 帳號並開啟 Space 網址（Private Space 僅你本人可存取）。
2. 點選瀏覽器的「分享 → 加入主畫面（Add to Home Screen）」，之後玩 PS5 時點一下圖示就能當成獨立 App 查詢。

---

## 注意事項
- **雲端 IP 查市集限制**：在 Hugging Face 雲端環境下，離線做裝精算、機制查詢、引路石正則與無頭 PoB2 審計都能 100% 正常運作；但即時呼叫 GGG 官方 Trade2 API 時，機房 IP 偶爾可能會遇到驗證或限流（403/429）。遇到時可直接把遊戲內 `Ctrl+C` 的裝備文字貼進來分析。
- **授權**：`poe2brain` 核心引擎採用 `GPL-3.0-only` 授權。
