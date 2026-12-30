![日內出場雷達](assets/hero.png)

# 日內出場雷達

[日內出場雷達 feat. SuperPy｜產品介紹與線上試玩](https://pypysuper-og.github.io/kgi-tw-exit-radar/) · 社群開源範例

**日內出場雷達是 Windows 上的台股當沖半自動交易工具。** 由你決定何時進場，工作台透過凱基 SuperPy API 追蹤多筆部位、成本與損益。可分別設定停利、停損、停板保護與時間出場條件。正式模式會送出真實委託。

**Windows 11 x64** · **Python 3.13** · **繁體中文** · [MIT](LICENSE)

## 三步開始

1. [下載 Windows 執行包](https://github.com/pypysuper-og/kgi-tw-exit-radar/releases/download/v0.7.9/Exit-Radar-0.7.9.zip)，完整解壓到可寫入的本機資料夾。
2. 雙擊 **`start.cmd`**。首次會自動準備專用 Python 與券商元件，完成後開啟 **Tauri 桌面工作台**。
3. 按 **「Demo 放映展示」**，看懂進場、部位變化與出場流程；想自己操作，再選 **「本機演練」**。

首次準備需要網路，之後會沿用已準備好的環境。如果想離線體驗，可在已有專用 Python 時執行 `start.cmd --skip-broker-setup`。[版本下載與更新說明](https://github.com/pypysuper-og/kgi-tw-exit-radar/releases)

## 不登入，先看一遍完整操作

90 秒展示從成交進場開始，依序呈現行情變動、停利、停損與同檔再次進場。支援暫停、重播及播放速度調整，隨時可以返回模式選擇。

![財神主題的工作台示意畫面，使用虛構商品顯示持倉、損益試算與出場狀態](assets/showcase.png)

展示使用合成行情與成交，無須登入券商，也不會送出真實委託。想親手設定條件、觀察觸發結果，可切換到「本機演練」，使用合成行情或行情回放練習。

## 部位、條件與回報，一個畫面掌握

- **多筆持倉一起看**：點選部位就能查看成本、剩餘股數及出場條件，現股與資券當沖分開追蹤。
- **按設定追蹤出場**：設定停利、停損、停板保護與時間條件，查看哪個條件觸發，以及當下的行情與委託狀態。
- **觸發停損後，部位已經賣出了嗎？** 工作台把條件觸發、委託送出和券商成交分開顯示。確認實際賣出多少股時，請看成交回報和剩餘股數。[看出場圖解](https://pypysuper-og.github.io/kgi-tw-exit-radar/guide.html#exit)
- **同檔反覆進出有紀錄**：同向加碼按剩餘部位更新均價，全部平倉後再進場建立新一輪持倉，保留歷史紀錄。
- **盤中重開可接續**：登入原帳號後讀取帳本，核對當日成交、庫存與原委託，完成後再恢復監控。

## 從練習到正式交易

**在手機買進，可以用電腦模擬出場嗎？**

可以。用同一個證券帳號登入，核對當日整股成交與部位後，使用[真實部位・模擬出場](https://pypysuper-og.github.io/kgi-tw-exit-radar/guide.html#hybrid)。工作台讀取實際部位與行情，觸發條件時只記錄本機訊號，券商庫存不會因這次模擬而減少。若只想用虛構情境練習，可直接選[本機演練](https://pypysuper-og.github.io/kgi-tw-exit-radar/guide.html#practice)。

| 模式 | 用途 | 委託處理 |
| --- | --- | --- |
| **本機演練** | 用合成、回放或另行登入取得的即時行情練習 | 本機撮合或指定價建倉 |
| **真實部位・模擬出場** | 讀取所選帳號的部位與行情，觀察出場條件 | 只記錄本機訊號 |
| **實單模式** | 依所選帳號的成交與核對結果管理出場 | 正式環境送出真實委託 |

本機演練時，展開「＋ 新增進場委託」。選「模擬下單」會依買賣盤撮合，沒有可成交的對手盤時，ROD 留單等候、IOC 取消餘量、FOK 無法全數成交就整筆取消。選「指定價建倉」可輸入張數和成交價，直接建立模擬部位。原有委託仍可能成交，可到「在途委託」查看或撤單。指定價不會改寫行情，停利停損等候新的有效成交。

「真實部位・模擬出場」會保留券商實際庫存，模擬結案只記在本機帳本。重新登入同一帳號後，已模擬出場的紀錄維持結案，同檔後續新增成交可繼續追蹤。

實單模式也能依手機或其他平台的進場成交建立監控，不必先從這個介面送進場單。使用前須完成 SuperPy API 開通、券商憑證及電子交易權限，並確認所選證券帳號、行情及出場設定。

適用單一證券帳號、一般盤整股股票和符合條件且具有有效價格範圍的新臺幣整張 ETF。模擬觸發價格不等於市場成交價格，實際結果仍取決於行情、對手量與券商回報。

## 遇到帳本核對異常時

[預設版操作圖解](https://pypysuper-og.github.io/kgi-tw-exit-radar/guide.html#recovery) · [財神版操作圖解](https://pypysuper-og.github.io/kgi-tw-exit-radar/guide.html?theme=caishen#recovery) · [常見問題](https://pypysuper-og.github.io/kgi-tw-exit-radar/#book-faq)

**實單模式下，想續抱或帳務一直無法核對時，先確認帳號、庫存、成交及在途委託。** 依需要選擇下列操作。

| 情況 | 操作與結果 |
|---|---|
| 只想自己處理其中一筆 | 在警告區選「逐筆處理部位」，或點開該筆部位，選「移交手動並收起圖示」。核對股票、方向和股數後按「確認並略過這一筆」。這一輪停止自動停利、停損和尾盤出場，其他部位維持原狀。仍可在「列表」查看持股、損益和待核對原因。 |
| 前日現股多單改為續抱 | 按「確認續抱」，或逐筆確認後按「檢視今日納管範圍」。工作台會根據目前庫存和今日成交核對期初持股。昨天留一張、今天又買一張，預覽應顯示保留庫存 1,000 股、今日現股 1,000 股。若今天已賣出昨天的持股，請核對賣出後的剩餘量。 |
| 重新核對仍失敗，需要重建整個帳號 | 選「手動重置帳本」，逐項核對保留庫存、已略過和今日要納管的股數。原帳本封存，交易參數、自選股及當日已用額度保留。同日已略過的部位須能對應原成交和剩餘股數，才會保留手動狀態。 |

略過不會平倉，也不會取消券商委託或消除庫存差異。若同一輪又有加碼，圖示會重新出現，合併部位仍由你手動處理。全部平倉後的新進場依正常規則重新監控。跨日仍有未解部位時，逐筆略過不會直接啟用今天的交易。

仍有有效委託、送撤單結果未明或成交明細不足時，請先核對原單。跨日信用與放空部位不能當作現股續抱。預覽後兩分鐘內確認，若帳號、連線、成交或股數已變動，請重新檢視。重建過程不會送單或撤單。**新帳本預設暫停，重開也會保留暫停狀態。** 待股數確認後，另按「檢視並恢復自動出場」。若已達出清時間或出場條件，恢復後可能立即送出實單。

## 安裝、更新與結束程式

主要入口為 **Windows 11 x64** 的 `start.cmd`。它會從 Python 官網下載約 11 MB 的 Python 3.13.17，驗證 SHA-256，放進 `%LOCALAPPDATA%\KGIExitRadar`。執行包已附 Tauri 視窗程式，使用 Windows 的 WebView2。如果同一帳本已開啟，啟動器會提示使用原實例。程式會自動選擇可用的本機連接埠。

首次啟動會在視窗中顯示券商元件準備階段。若網路或本機政策使準備未完成，可以先使用展示、本機演練，之後再從登入畫面重試。環境準備不會登入券商或送出委託。可執行 `start.cmd --prepare-only` 單獨準備環境。

在實單或真實部位模擬出場模式開啟「交易參數」時，若尚未確認帳號，會先開啟登入視窗，等所選帳本就緒後回到交易參數。本機演練可直接調整。

**更新前先正常結束程式並保留原帳本。** 啟動新版後，登入原帳號並完成核對，再恢復監控。使用瀏覽器時，請按工作台的「結束程式」完成收尾，關閉分頁不會停止後端服務。

### 瀏覽器入口

想改用瀏覽器時，先正常結束原工作台，再在程式資料夾開啟終端機，執行：

```powershell
.\start.cmd --browser
```

從 GitHub 自動產生的原始碼 ZIP 開始，也可以用上述指令。已備妥 **Python 3.13 x64** 的開發者可直接執行以下指令開啟離線功能。

```powershell
py -3.13 -B -X utf8 run.py --open
```

開發者若已備妥 uv，可依鎖定套件啟動。

```powershell
uv run --locked --python 3.13.5 python -B -X utf8 run.py --open
```

<details>
<summary>Windows 啟動問題與原始碼建置</summary>

雙擊 `start.cmd` 失敗時會保留視窗並顯示卡住的步驟。可查看 `%LOCALAPPDATA%\KGIExitRadar` 下的 `setup.log`、`startup.log`、`broker-setup.log` 或帳本資料夾內的 `tauri-startup.log`。下載中斷可檢查網路後重試。

若 Windows 政策阻擋入口或原生元件，請保留原有安全設定。已核准安裝 Python 的環境可使用上方的[瀏覽器入口](#瀏覽器入口)開啟離線功能。

程式來源集中在 `exit_radar/`，Tauri 視窗在 `src-tauri/`。需自行建置桌面版時，先備妥 [Tauri 的 Windows 建置環境](https://v2.tauri.app/start/prerequisites/#windows)，再執行 `cargo build --release --locked --features tauri/custom-protocol --manifest-path src-tauri/Cargo.toml`，將產生的 `exit-radar.exe` 放到專案的 `desktop/`。使用 `start.cmd --runtime "帳本資料夾"` 可明確指定原帳本。

</details>

## 資料與驗證範圍

帳本與操作紀錄保存在本機，公開版本不附帳號、憑證或交易資料。模擬出場紀錄依帳號分開保存，沿用既有 SQLite 帳本格式。

已使用合成資料驗證展示、出場規則、舊帳本接續、Tauri 桌面及瀏覽器入口。正式券商登入、即時對帳與實單流程仍需另行驗證。

歡迎透過 [Issues](https://github.com/pypysuper-og/kgi-tw-exit-radar/issues) 提供使用情境、版本與重現步驟。附上畫面或錯誤紀錄前，請移除帳號、憑證與個人交易資料。

## 授權與相關資源

專案程式碼、文件與隨附圖像採 [MIT License](LICENSE)。字型保留各自的 SIL Open Font License 1.1 授權：[Montserrat](exit_radar/static/fonts/Montserrat-OFL.txt)、[Source Han Sans TW](exit_radar/static/fonts/SourceHanSans-LICENSE.txt)。

KGI SuperPy SDK、Microsoft WebView2 與其他相依套件依各自授權及服務條款使用。MIT 不替代券商的 API 使用資格。

- [KGI SuperPy 官方文件](https://superpy.kgieworld.com.tw/kgipythonapi/)
- [社群 KGI SuperPy 開發 Skill](https://github.com/pypysuper-og/kgi-superpy-tw)
- [美股網格工作台](https://github.com/pypysuper-og/kgi-us-grid-web)
- [uv 文件](https://docs.astral.sh/uv/)
