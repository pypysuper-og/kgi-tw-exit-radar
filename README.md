# 日內出場雷達

**進場你決定，出場有依據。**

台股盤中，同時盯幾筆持倉，最怕忙著看新機會，漏看原本設定好的出場條件。日內出場雷達把**持倉、損益試算與出場狀態**集中在同一個畫面，用一顆顆動態泡泡呈現部位，協助你按照設定追蹤停利、停損、停板保護與時間出場。

[![MIT 授權](https://img.shields.io/badge/License-MIT-2563eb.svg)](LICENSE)
![Windows 11 x64](https://img.shields.io/badge/Windows-11%20x64-2563eb)
![Python 3.13](https://img.shields.io/badge/Python-3.13-10b981)
![繁體中文](https://img.shields.io/badge/介面-繁體中文-0f766e)

## 三步開始

1. **下載、解壓縮。** [下載日內出場雷達 v0.7.1](https://github.com/pypysuper-og/kgi-tw-exit-radar/releases/download/v0.7.1/Exit-Radar-0.7.1.zip)，完整解壓到簡短、可寫入的本機資料夾。
2. **開啟工作台。** 雙擊 **`start.vbs`**，首次會連網準備執行環境。若 Windows 政策擋下腳本，可使用下方的[瀏覽器入口](#瀏覽器入口)。
3. **先看 90 秒展示。** 在起始畫面按 **「先看 90 秒展示」**，不必登入券商，就能看懂進場、持倉變化與出場流程。看完再選「本機演練」，親手試一次。

桌面入口以 Windows 11 x64 為目標。首次準備包含 Python 與套件下載，時間依網路而定。不同 Windows 執行政策與 Smart App Control 設定會影響啟動，詳見[安裝與啟動](#安裝與啟動)。[版本下載與更新說明](https://github.com/pypysuper-og/kgi-tw-exit-radar/releases)

![日內出場雷達概念主視覺：進場你決定，出場有依據](assets/hero.png)

> 主視覺為 AI 生成概念圖。實際操作畫面見下方展示截圖。

## 讓每筆持倉，都有清楚的下一步

| 盤中常遇到的事 | 雷達如何協助 |
| --- | --- |
| 同時看好幾檔，容易顧此失彼 | 把多筆持倉放在同一個畫面，點選泡泡查看成本、剩餘股數與出場條件。 |
| 想按紀律出場，卻總在臨場猶豫 | 事先設定停利、停損、停板保護與時間條件，持續追蹤觸發原因。 |
| 畫面跳出訊號，不確定到底成交了沒 | 分開顯示出場觸發、送出委託與成交結果，保留行情及對帳狀態。 |
| 同一檔加碼、減碼後，成本越算越亂 | 同向加碼按剩餘部位更新均價，全部平倉後再進場建立新一輪持倉。 |
| 想先看規則會如何處理自己的部位 | 選「真實部位・模擬出場」，讀取持倉與行情，將出場訊號記在本機。 |
| 盤中重開，擔心忘記先前處理到哪 | 保留本機帳本，登入原帳號後核對成交、庫存與委託，再恢復監控。 |

## 90 秒，看懂一整輪進出場

展示從成交進場開始，帶你看價格變動、停利、停損與同檔再次進場。支援暫停、重播與播放速度調整，適合第一次使用，也適合向朋友介紹操作方式。

![實際展示介面：多筆持倉以泡泡呈現，出場結果與損益試算同步顯示](assets/showcase.png)

> 上圖為本程式的實際展示截圖，使用合成行情、成交與損益試算。數字僅供示範，不代表真實帳戶、成交結果或投資績效。展示不必登入，也不送出真實委託。

想自己操作，切換到 **「本機演練」**，用合成行情或行情回放熟悉規則，再視需求接上券商服務。

## 從看懂，到演練，再到自己的交易流程

| 模式 | 適合做什麼 | 行情與部位來源 | 出場如何處理 |
| --- | --- | --- | --- |
| **90 秒展示** | 先看懂畫面與操作 | 預設合成資料 | 展示動畫，無須登入 |
| **本機演練** | 自己設定、練習進出場 | 合成、回放，或另行登入取得的即時行情 | 本機撮合，委託留在本機 |
| **真實部位・模擬出場** | 觀察規則在自己持倉上的觸發情形 | 登入後讀取所選帳號的成交、庫存與行情 | 只記錄本機訊號，券商部位仍依實際庫存顯示 |
| **實單模式** | 透過 SuperPy 管理出場委託 | 所選證券帳號與券商回報 | 正式環境會依條件送出真實委託 |

真實部位的模擬出場紀錄依帳號保存。重新登入同一帳號後，先前模擬出場維持結案，同檔後續新增成交可另行追蹤。現股與資券當沖分開配對及計算。

**使用實單模式前，請先確認帳號、交易權限、行情與出場設定。** 券商模式需要已啟用 SuperPy API 的帳號、憑證及電子交易權限。進場成交也可能來自手機或其他平台，工作台會依所選帳號的成交與核對結果管理符合範圍的部位。

目前範圍為單一證券帳號、台股一般股票盤中整股。本版以合成資料驗證展示、出場規則與舊帳本接續，尚未完成正式券商登入、即時行情對帳及實單驗收。模擬觸發價格不保證可在市場成交，實際結果取決於行情、對手量與券商回報。

## 安裝與啟動

### Windows 桌面入口

完整解壓後執行 `start.vbs`。首次準備會核對固定版本 uv 和 WebView2 的 SHA-256，透過 uv 準備 Python **3.13.5** 及鎖定套件，包含 `kgisuperpy 2.1.2`。後續沿用已準備的環境。

Windows 必須允許執行這些腳本與相依程式。程式不會修改執行政策或關閉防護，若被擋下，可改用已核准的 Python 瀏覽器入口。乾淨 Windows 的完整首次安裝及 Smart App Control 啟用環境仍需另行驗證。

準備失敗時，可查看程式資料夾內的 `.setup/status.json` 與 `.setup/setup.log`。若 Windows 在 PowerShell 執行前就擋下腳本，這些檔案可能尚未建立。[Windows PowerShell 執行政策說明](https://learn.microsoft.com/powershell/module/microsoft.powershell.core/about/about_execution_policies?view=powershell-5.1)

### 瀏覽器入口

已安裝並允許執行 **Python 3.13 x64** 時，在程式資料夾開啟終端機，執行下列指令，就能先使用合成展示與離線演練。

```powershell
py -3.13 -B -X utf8 run.py --open
```

開發者若已備妥 uv，可使用鎖定套件啟動瀏覽器工作台。

```powershell
uv run --locked --python 3.13.5 python -B -X utf8 run.py --open
```

**結束時請使用工作台的「結束程式」。** 只關閉瀏覽器分頁，後端服務仍會執行。更新前也請先正常結束程式並保留原帳本，重新登入後完成核對，再恢復監控。

## 開源，讓操作與規則都看得見

這個儲存庫提供執行所需的 Python 原始碼、前端介面、啟動程式與相依鎖檔。帳本與操作資料保存在本機，公開版本不附帳號、憑證或交易紀錄。

有想改善的操作情境，歡迎到 [Issues](https://github.com/pypysuper-og/kgi-tw-exit-radar/issues) 回報版本、重現步驟與遮蔽後的錯誤畫面。請先移除帳號、憑證及個人交易資料。

## 授權與相關資源

由 **pypysuper-og** 發佈。專案原始碼、文件、AI 生成主視覺與財神插畫，以及自行繪製的雷達圖示採 [MIT License](LICENSE)。隨附字型依各自的 SIL Open Font License 1.1 提供。[Montserrat](consulting_demo/static/fonts/Montserrat-OFL.txt) · [Source Han Sans TW](consulting_demo/static/fonts/SourceHanSans-LICENSE.txt)

SuperPy SDK、Microsoft WebView2 及其他下載相依套件適用各自的授權與服務條款。MIT 不替代券商的 API 使用資格。本專案為使用 KGI SuperPy SDK 的社群工具。

- [KGI SuperPy 官方文件](https://superpy.kgieworld.com.tw/kgipythonapi/)
- [社群 KGI SuperPy 開發 Skill](https://github.com/pypysuper-og/kgi-superpy-tw)
- [美股網格工作台](https://github.com/pypysuper-og/kgi-us-grid-web)
- [uv 文件](https://docs.astral.sh/uv/)

`#台股` `#當沖` `#出場管理` `#KGI` `#SuperPy` `#Python` `#MIT`
