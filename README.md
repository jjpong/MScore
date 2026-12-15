# 簡譜

個人用的簡譜網站。歌譜內容已加密，需要密碼才能開啟。

## 架構

| 檔案 | 內容 | 加密 |
|---|---|---|
| `index.html` | 目錄（輸入密碼、依歌名／歌手筆畫排序） | 否 |
| `song.html` | 共用播放器：簡譜／五線譜顯示、移調、固定調、和弦圖（烏克麗麗／吉他）、播放與伴奏、雙頁、列印、MusicXML、另存離線檔 | 否 |
| `lib/abcjs.js` | 五線譜與播放程式庫 abcjs 6.7.3 | 否 |
| `setup.html` | 設定密碼（產生 `key.json`） | 否 |
| `key.json` | 用密碼鎖住的主金鑰 | 由密碼保護 |
| `catalog.bin` | 目錄清單 | AES-256-GCM |
| `s/<id>.bin` | 每首歌的樂譜資料（JSON） | AES-256-GCM |

開啟 `song.html?id=<id>` 時，播放器解密 `s/<id>.bin`，填入資料後才執行主程式。
修改功能只要改 `song.html`，所有歌立即套用。

「另存檔案」會把播放器、abcjs 與目前的樂譜（含編輯）打包成一個可離線開啟的 HTML。

## 樂譜資料格式（`s/<id>.bin` 解密後）

```json
{
 "id": "xiao-xing-yun",
 "title": "小幸運 簡譜",          // 瀏覽器分頁標題
 "h1": "小幸運",                  // 頁面大標題
 "credit": "詞：… 曲：… 唱：…",   // 標題右下
 "foot": "說明文字",
 "src": "K:F [F]0_3_{我} …",       // 簡譜原始碼（語法見下）
 "tempo": 78,
 "file": "小幸運 簡譜",            // 另存檔名
 "store": "xxy",                  // 編輯內容的 localStorage key
 "aokey": "audioOptsXxy",         // 播放設定的 localStorage key（每首各自一組）
 "inst": "piano",                 // 預設伴奏樂器 piano / guitar / strings
 "ARR": [[[位置, MIDI, 長度], …], …],  // 選用：原編曲伴奏，每小節一組，單位為 16 分音符
 "arrLabel": "鋼琴原編曲伴奏",     // 選用：伴奏選單名稱
 "arrVol": 60,                    // 選用：原編曲伴奏音量
 "PRE": {"0": [[位置, MIDI, 長度], …]},  // 選用：選其他伴奏節奏時，這些小節仍用固定伴奏（前奏、間奏）
 "PREBASE": "F",                  // ARR／PRE 音符所在的調（移調時以此換算）
 "TONIC": 70,                     // 建議填：第一個調性的「1」是哪個 MIDI 音（70＝B♭4），旋律八度固定不變
 "MELOCT": 1                      // 選用（舊）：未指定 TONIC 時，自動判斷的八度再升降
}
```

## 簡譜語法

一行文字是一行譜；音符依拍分組，以空白分隔。

- `1`–`7` 音、`0` 休止、`-` 延長一拍；`'` 高八度、`,` 低八度；`#`／`b` 寫在數字前表示升降（如 `#4`）
- `_` 八分（一條線）、`=` 十六分（兩條線）、`.` 附點；`-_`、`-=` 為半拍、四分之一拍的延長
- `( )` 圓滑線；同音時為連結線（可跨小節）
- `[C]` 和弦、`{字}` 歌詞、`^` 三連音、`<1'>` 倚音
- `K:F` 調性（第一個為全曲主調，之後為轉調）、`T:2/4` 換拍號
- `|` `||` `|:` `:|` 小節線與反覆
- `!p` `!mp` `!mf` `!f` 強弱、`!<` `!>` 漸強漸弱開始、`!/` 結束、`!cresc` `!dim`

## 維護工具

```
export MUSESCORE_KEY='主金鑰'
python3 tools/songtool.py list
python3 tools/songtool.py get xiao-xing-yun song.json
python3 tools/songtool.py put song.json --title 小幸運 --ts 3 --artist 田馥甄 --as 5
```

需要 `pip install cryptography`。

## 和弦圖

工具列「和弦圖」可選烏克麗麗（GCEA）或吉他（標準調音）。常見和弦用標準按法（吉他橫按和弦用 E 型／A 型），其他和弦由程式依組成音搜尋最順手的按法；烏克麗麗的轉位和弦用原和弦按法。設定存在 localStorage（`chordDiagram`），全部歌曲共用。
