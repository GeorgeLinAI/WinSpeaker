# Speaker.py 技術說明書

> **版本**：重構版（含 Bug 修正）  
> **適用環境**：Windows（依賴 Windows MCI API）  
> **Python 需求**：3.10+

---

## 目錄

1. [模組簡介](#1-模組簡介)
2. [依賴套件](#2-依賴套件)
3. [架構總覽](#3-架構總覽)
4. [類別詳細說明](#4-類別詳細說明)
   - [TextSegmenter](#41-textsegmenter)
   - [WindowsMCIPlayer](#42-windowsmciplayer)
   - [TTSStreamSession](#43-ttssstreamsession)
   - [SyncTTSStreamSession](#44-syncttssstreamsession)
   - [LLMSpeaker](#45-llmspeaker)
5. [使用範例](#5-使用範例)
   - [情境一：將文字轉為音檔（非串流）](#情境一將文字轉為音檔非串流)
   - [情境二：asyncio 環境中的串流播放](#情境二asyncio-環境中的串流播放)
   - [情境三：Streamlit 同步串流播放](#情境三streamlit-同步串流播放)
   - [情境四：搭配 LLM API 串流播放（實戰）](#情境四搭配-llm-api-串流播放實戰)
6. [支援的語音清單](#6-支援的語音清單)
7. [注意事項與限制](#7-注意事項與限制)

---

## 1. 模組簡介

`Speaker.py` 是一個整合 **Microsoft Edge TTS**（`edge-tts`）與 **Windows MCI 播放器** 的文字轉語音（TTS）模組。

### 核心設計目標

| 目標         | 說明                                                         |
| ------------ | ------------------------------------------------------------ |
| **串流優先** | 在 LLM 尚未輸出完畢時，即可同步開始生成並播放語音，大幅降低感知延遲 |
| **順序保證** | 使用 `asyncio.Future` 佔位機制，確保多個音檔並發生成後仍按原始順序播放 |
| **環境兼容** | 同時支援純 asyncio 環境與 Streamlit/Jupyter 等同步環境       |
| **自動斷句** | 內建 `TextSegmenter`，將 LLM 輸出的碎片文字智慧切分為適合朗讀的句子 |

---

## 2. 依賴套件

```bash
uv add edge-tts markdown beautifulsoup4 nest-asyncio
```

| 套件             | 用途                                            |
| ---------------- | ----------------------------------------------- |
| `edge-tts`       | 呼叫 Microsoft Edge TTS 服務生成語音            |
| `markdown`       | 將 Markdown 格式文字轉換為 HTML                 |
| `beautifulsoup4` | 從 HTML 提取純文字，去除標記符號                |
| `nest-asyncio`   | 解決 Jupyter / Streamlit 的巢狀 event loop 衝突 |

---

## 3. 架構總覽

```
LLMSpeaker（主控制器）
├── _resolve_voice()         # 語音名稱解析
├── text_to_file()           # 非串流：文字→音檔
├── create_stream_session()  # 建立 asyncio 串流會話
└── create_sync_stream_session()  # 建立同步串流會話（Streamlit 用）

TTSStreamSession（asyncio 串流會話）
├── TextSegmenter            # 斷句器
├── asyncio.Queue            # 有序播放佇列（以 Future 佔位）
├── asyncio.Semaphore(2)     # 限制並發 TTS 生成數
├── input_chunk()            # 接收 LLM 串流文字
├── end_of_stream()          # 通知結束並等待播放完畢
└── _playback_loop()         # 背景播放任務

SyncTTSStreamSession（同步橋接器）
├── 獨立 asyncio event loop（在背景執行緒中）
├── 獨立 WindowsMCIPlayer（避免跨執行緒 race condition）
└── 同步包裝：input_chunk() / end_of_stream() / stop()

WindowsMCIPlayer（底層播放器）
└── ctypes → winmm.dll（Windows MCI API）
```

### 串流播放時序圖

```
LLM 輸出碎片文字
      │
      ▼
TextSegmenter.feed()   ←── 智慧斷句
      │ 產生完整句子
      ▼
asyncio.Queue  ←── Future 佔位（保證順序）
      │                │
      │         _generate_and_set_future()
      │         （並發生成，最多 2 個同時進行）
      │                │
      ▼                ▼
_playback_loop()  ← await Future（等音檔就緒）
      │
      ▼
WindowsMCIPlayer.play()  → 播放 MP3
      │
      ▼
_safe_remove()  → 清理暫存檔
```

---

## 4. 類別詳細說明

### 4.1 TextSegmenter

**功能**：將 LLM 輸出的碎片文字智慧切分為可朗讀的句子。

#### 初始化參數

| 參數         | 類型 | 預設值 | 說明                   |
| ------------ | ---- | ------ | ---------------------- |
| `min_length` | int  | 15     | 弱斷句的最小字數閾值   |
| `max_length` | int  | 40     | 強制斷句的最大字數上限 |

#### 斷句優先順序

1. **強斷句**（立即切割）：`。！？\n;!?` 以及「英文句點後接空白」
2. **弱斷句**（達到 `min_length` 後切割）：`，,：:`
3. **強制斷句**（達到 `max_length` 仍無標點）：直接在 `max_length` 處截斷

#### 方法

```python
segmenter = TextSegmenter(min_length=15, max_length=40)

# 輸入文字片段，回傳切分好的句子列表
sentences = segmenter.feed("今天天氣很好，適合出去走走。")

# 串流結束時，強制輸出緩衝區中的剩餘文字
remaining = segmenter.flush()
```

---

### 4.2 WindowsMCIPlayer

**功能**：透過 Windows MCI API（`winmm.dll`）播放 MP3 音檔。

> [!WARNING]
> 此類別僅支援 **Windows** 作業系統。

#### 方法

| 方法                    | 說明                           |
| ----------------------- | ------------------------------ |
| `async play(file_path)` | 非阻塞播放，等待播放完畢後返回 |
| `stop()`                | 立即中止目前播放               |
| `close(alias)`          | 關閉 MCI 設備，釋放檔案鎖      |

#### 技術細節

- 每次播放使用唯一的 `alias`（`tts_{id}_{timestamp}`），支援多個播放器實例共存
- 播放狀態透過 `asyncio.sleep(0.05)` 輪詢 MCI `status mode` 指令
- `stop()` 後會清除 `_current_alias`，中斷播放迴圈

---

### 4.3 TTSStreamSession

**功能**：處理 LLM 串流輸出的語音播放會話（**asyncio 環境使用**）。

> [!IMPORTANT]
> 此類別必須在 asyncio event loop 中使用，通常透過 `LLMSpeaker.create_stream_session()` 建立。

#### 方法

```python
# 接收 LLM 輸出的文字片段（可多次呼叫）
await session.input_chunk("今天的天氣")

# 串流結束，等待所有音訊播放完畢
await session.end_of_stream()

# 立即停止並清理所有暫存檔
await session.stop()
```

#### 內部機制

- **並發生成**：`asyncio.Semaphore(2)` 限制同時最多 2 個 TTS 生成請求
- **順序保證**：Future 先放入 Queue 佔位，音檔生成後再 `set_result()`，播放器 `await` Future 等待就緒
- **容錯**：TTS 生成失敗時，`future.set_result(None)` 跳過該句，不中斷後續播放

---

### 4.4 SyncTTSStreamSession

**功能**：同步環境（Streamlit、Jupyter）的串流播放橋接器。

#### 設計原理

```
主執行緒（同步）          背景執行緒（asyncio loop）
─────────────────         ──────────────────────────
input_chunk()      ──→    run_coroutine_threadsafe()
end_of_stream()    ──→    run_coroutine_threadsafe()
stop()             ──→    run_coroutine_threadsafe()
```

在背景執行緒維護一個獨立的 asyncio event loop，主執行緒透過 `run_coroutine_threadsafe` 將任務投遞進去。

#### 方法

```python
session = speaker.create_sync_stream_session()

# 輸入文字片段（阻塞，確保送入佇列後再返回）
session.input_chunk("今天天氣很好")

# 結束串流
session.end_of_stream(wait=True)   # 等待播放完畢（預設）
session.end_of_stream(wait=False)  # 在背景完成後自動關閉

# 立即停止
session.stop()

# 手動關閉資源（end_of_stream 後會自動呼叫）
session.close()
```

> [!NOTE]
> `_closed` 旗標確保 `close()` 被重複呼叫時不會發生錯誤。

---

### 4.5 LLMSpeaker

**功能**：整合所有功能的主控制器，是使用者的主要入口點。

#### 初始化

```python
speaker = LLMSpeaker(
    voice="zh",         # 語音角色（簡寫或完整名稱均可）
    rate="+10%",        # 語速：+N% 加速，-N% 減速
    volume="+0%"        # 音量：+N% 增大，-N% 減小
)
```

#### 主要方法

| 方法                                         | 回傳                   | 說明                        |
| -------------------------------------------- | ---------------------- | --------------------------- |
| `await text_to_file(text, path, voice_name)` | None                   | 將文字合成並儲存為音檔      |
| `create_stream_session(voice_name)`          | `TTSStreamSession`     | 建立 asyncio 串流會話       |
| `create_sync_stream_session(voice_name)`     | `SyncTTSStreamSession` | 建立同步串流會話            |
| `markdown_to_plain_text(md_text)`            | str                    | 靜態方法：Markdown → 純文字 |

---

## 5. 使用範例

### 情境一：將文字轉為音檔（非串流）

適合：一次性文字轉語音、預先生成音檔。

```python
import asyncio
from Speaker import LLMSpeaker

async def main():
    speaker = LLMSpeaker(voice="zh", rate="+5%")
    
    text = """
    # 今日報告
    
    今天的股市**大幅上漲**，主要原因是科技股的強勁表現。
    分析師預測，這波漲勢可能持續到下個月底。
    """
    
    # Markdown 會自動被清理，輸出純文字語音
    await speaker.text_to_file(text, "output.mp3")
    print("音檔已生成：output.mp3")

asyncio.run(main())
```

---

### 情境二：asyncio 環境中的串流播放

適合：純 asyncio 應用、FastAPI 後端服務。

```python
import asyncio
from Speaker import LLMSpeaker

async def simulate_llm_stream():
    """模擬 LLM 逐 token 輸出"""
    chunks = [
        "今天天氣", "非常晴朗，", "適合出門", "踏青。\n",
        "氣溫大約", "二十五度，", "微風輕拂，", "令人心曠神怡。"
    ]
    for chunk in chunks:
        await asyncio.sleep(0.1)  # 模擬 LLM 生成延遲
        yield chunk

async def main():
    speaker = LLMSpeaker(voice="zh", rate="+0%")
    session = speaker.create_stream_session()
    
    try:
        # 逐步輸入串流文字
        async for chunk in simulate_llm_stream():
            print(f"收到：{chunk!r}")
            await session.input_chunk(chunk)
        
        # 通知串流結束，等待所有音訊播放完畢
        await session.end_of_stream()
        print("播放完畢！")
        
    except Exception as e:
        # 發生錯誤時立即停止並清理
        await session.stop()
        raise

asyncio.run(main())
```

---

### 情境三：Streamlit 同步串流播放

適合：Streamlit 應用、Jupyter Notebook。

```python
# streamlit_app.py
import streamlit as st
from Speaker import LLMSpeaker

speaker = LLMSpeaker(voice="zh", rate="+5%")

st.title("語音朗讀助手")
user_input = st.text_area("輸入要朗讀的文字：")

if st.button("開始朗讀"):
    session = speaker.create_sync_stream_session()
    
    try:
        # 模擬串流輸入（實際使用時替換為 LLM API 的串流輸出）
        words = user_input.split("，")
        for word in words:
            session.input_chunk(word + "，")
        
        # 等待播放完畢（阻塞直到結束）
        session.end_of_stream(wait=True)
        st.success("朗讀完畢！")
        
    except Exception as e:
        session.stop()
        st.error(f"發生錯誤：{e}")

if st.button("立即停止"):
    st.warning("已停止播放")
```

---

### 情境四：搭配 LLM API 串流播放（實戰）

#### 4-A：搭配 OpenAI / 相容 API（asyncio）

```python
import asyncio
from openai import AsyncOpenAI
from Speaker import LLMSpeaker

async def stream_and_speak(prompt: str):
    client = AsyncOpenAI()
    speaker = LLMSpeaker(voice="zh", rate="+10%")
    session = speaker.create_stream_session()
    
    full_text = ""
    
    try:
        stream = await client.chat.completions.create(
            model="gpt-4o",
            messages=[{"role": "user", "content": prompt}],
            stream=True
        )
        
        async for chunk in stream:
            delta = chunk.choices[0].delta.content or ""
            if delta:
                full_text += delta
                print(delta, end="", flush=True)
                # 將 LLM 輸出直接送入 TTS 串流
                await session.input_chunk(delta)
        
        print()  # 換行
        await session.end_of_stream()
        
    except KeyboardInterrupt:
        print("\n[使用者中斷]")
        await session.stop()
    
    return full_text

asyncio.run(stream_and_speak("用三句話介紹台灣的美食文化。"))
```

#### 4-B：搭配 Streamlit + LLM API（同步）

```python
import streamlit as st
from openai import OpenAI
from Speaker import LLMSpeaker

def main():
    st.title("AI 語音對話")
    
    speaker = LLMSpeaker(voice="zh", rate="+5%")
    client = OpenAI()
    
    if prompt := st.chat_input("輸入問題："):
        with st.chat_message("assistant"):
            placeholder = st.empty()
            full_response = ""
            
            # 建立同步串流會話
            tts_session = speaker.create_sync_stream_session()
            
            try:
                stream = client.chat.completions.create(
                    model="gpt-4o",
                    messages=[{"role": "user", "content": prompt}],
                    stream=True
                )
                
                for chunk in stream:
                    delta = chunk.choices[0].delta.content or ""
                    if delta:
                        full_response += delta
                        placeholder.markdown(full_response + "▌")
                        # 同步送入 TTS（不阻塞 UI 更新）
                        tts_session.input_chunk(delta)
                
                placeholder.markdown(full_response)
                # 背景完成播放，不阻塞 UI
                tts_session.end_of_stream(wait=False)
                
            except Exception as e:
                tts_session.stop()
                st.error(f"錯誤：{e}")

main()
```

#### 4-C：不同語言切換

```python
import asyncio
from Speaker import LLMSpeaker

async def multi_language_demo():
    speaker = LLMSpeaker()  # 預設中文
    
    # 中文朗讀
    zh_session = speaker.create_stream_session(voice_name="zh")
    await zh_session.input_chunk("歡迎使用語音助手。今天天氣很好。")
    await zh_session.end_of_stream()
    
    # 英文朗讀
    en_session = speaker.create_stream_session(voice_name="en")
    await en_session.input_chunk("Welcome to the voice assistant. Today is a beautiful day.")
    await en_session.end_of_stream()
    
    # 日文朗讀
    ja_session = speaker.create_stream_session(voice_name="ja")
    await ja_session.input_chunk("音声アシスタントへようこそ。今日はいい天気ですね。")
    await ja_session.end_of_stream()

asyncio.run(multi_language_demo())
```

---

## 6. 支援的語音清單

| 簡寫 / 語言名     | 完整語音 ID             | 說明             |
| ----------------- | ----------------------- | ---------------- |
| `zh` / `chinese`  | `zh-TW-HsiaoChenNeural` | 台灣中文（女聲） |
| `ja` / `japanese` | `ja-JP-NanamiNeural`    | 日語（女聲）     |
| `th` / `thai`     | `th-TH-PremwadeeNeural` | 泰語（女聲）     |
| `en` / `english`  | `en-GB-LibbyNeural`     | 英式英語（女聲） |

> [!TIP]
> 若需要其他語音，可直接傳入完整的 Edge TTS 語音 ID，例如：
>
> ```python
> speaker = LLMSpeaker(voice="zh-TW-YunJheNeural")  # 台灣中文男聲
> ```
>
> 完整語音清單可透過 `edge-tts --list-voices` 查詢。

---

## 7. 注意事項與限制

> [!WARNING]
> **僅支援 Windows**：`WindowsMCIPlayer` 使用 `ctypes.windll.winmm`，無法在 macOS / Linux 上運行。

> [!IMPORTANT]
> **需要網路連線**：`edge-tts` 透過 Microsoft 伺服器生成語音，必須保持網路連線。離線環境請考慮使用本地 TTS 引擎（如 `pyttsx3`）替換底層實作。

> [!NOTE]
> **暫存檔自動清理**：生成的 MP3 暫存檔存放於系統 `%TEMP%` 目錄，播放完畢後自動刪除。若程式意外中止，可手動刪除 `tts_*.mp3` 格式的暫存檔。

### 常見問題

| 問題                       | 原因                                    | 解決方法                                          |
| -------------------------- | --------------------------------------- | ------------------------------------------------- |
| `[MCI 錯誤]` 出現在 stderr | 音檔尚未完全寫入就嘗試播放              | 通常為暫時性問題，`_safe_remove` 會重試           |
| 最後幾個字沒有被朗讀       | 忘記呼叫 `end_of_stream()`              | 確保每次串流結束後都呼叫此方法                    |
| Streamlit 應用卡頓         | `end_of_stream(wait=True)` 阻塞主執行緒 | 改用 `end_of_stream(wait=False)`                  |
| TTS 生成太慢               | 網路延遲或句子過長                      | 調整 `TextSegmenter` 的 `max_length` 參數縮短句子 |
