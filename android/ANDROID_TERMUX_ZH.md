# Android 平板免 Root 本機架設指南（Termux + Ubuntu）

這份指南讓你可以直接在 **Android 平板本機** 執行完整版 `poe2brain`（Patch 0.5.5 做裝期望計算、繁體中文機制查詢、引路石正則、無頭 LuaJIT PoB2），**不需開 PC、不需雲端伺服器、也不會被機房 IP 擋市集**。

---

## 一、事前準備（僅需做一次）

1. **安裝 Termux（⚠️ 請勿從 Google Play 下載）**
   - Google Play 上的 Termux 多年未更新且已停止維護。
   - 請從 **GitHub Releases**（下載 `termux-app_..._arm64-v8a.apk`）或 **F-Droid** 安裝最新版 Termux：
     - GitHub：<https://github.com/termux/termux-app/releases>
     - F-Droid：<https://f-droid.org/packages/com.termux/>
2. **將壓縮包放入平板的 `Download` 資料夾**
   - 把 `poe2brain-tablet-android.zip` 傳到 Android 平板的 **下載（Download）** 資料夾。
3. **建議將 Termux 設為電池「不受限制」**
   - 到 Android **設定 → 應用程式 → Termux → 電池**，選「不受限制」，避免玩 PS5 時在背景被系統休眠清掉。

---

## 二、4 行指令完成安裝（直接複製貼進 Termux）

打開 Termux 後，依序貼上執行（第一次執行 `termux-setup-storage` 時，Android 會跳出權限視窗，請點**允許**）：

```bash
termux-setup-storage
pkg install -y unzip
unzip -o ~/storage/downloads/poe2brain-tablet-android.zip -d ~
bash ~/poe2brain-tablet/android/install_termux.sh
```

> ⏱️ 安裝過程會自動建立 Ubuntu 環境、拉取 `poe2brain` 並編譯無頭 LuaJIT PoB2，約需 **3～6 分鐘**（依平板網路與 CPU 速度而定）。
> 若只想先跑做裝精算、機制查詢與正則，想略過 PoB2 編譯加快安裝，可改執行：
> `bash ~/poe2brain-tablet/android/install_termux.sh --skip-pob2`

---

## 三、設定 API Key（讓 AI 回答繁體中文）

在 Termux 執行以下指令編輯設定檔（寫一次即可，之後每次啟動會自動載入）：

```bash
nano ~/.poe2brain.env
```

取消註解並填入你的金鑰（推薦使用 Google Gemini，預設 `gemini-3.8-flash`）：

```env
GEMINI_API_KEY=你的_Gemini_API_Key
GEMINI_MODEL=gemini-3.8-flash
```

按 `Ctrl + O` → `Enter` 存檔，再按 `Ctrl + X` 離開。
（若你暫時沒有 API Key，也可以跳過這步，啟動後直接使用網頁裡的 **「🧰 免 API Key 工具箱」**。）

---

## 四、每次玩 PS5 時的啟動方式

1. 打開 Termux，輸入：
   ```bash
   bash ~/start-poe2brain.sh
   ```
   （若你有安裝 **Termux:Widget**，腳本已自動放到 `~/.shortcuts/PoE2Brain.sh`，可直接做桌面捷徑一鍵啟動。）
2. 打開平板瀏覽器（Chrome 等）前往：
   **`http://127.0.0.1:7860`**
3. 建議在 Chrome 右上角點「**加到主畫面**」，以後玩 PS5 時在桌面點兩下就能查詢！
4. 要讓同一個家裡 Wi-Fi 的手機也能連這台平板，改用 `bash ~/start-poe2brain.sh --lan` 啟動即可。
