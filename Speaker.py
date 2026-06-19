# -*- coding: utf-8 -*-
import sys
import os
import re
import uuid
import time
import ctypes
import asyncio
import tempfile
import threading
import edge_tts
import markdown
from bs4 import BeautifulSoup

# 核心防禦層：引入巢狀非同步補丁，徹底解決 Jupyter/Streamlit 的環境衝突
try:
    import nest_asyncio
    nest_asyncio.apply()
except ImportError:
    pass

class TextSegmenter:
    """文字切段器，將串流文字依中英文標點符號切分成適合 TTS 朗讀的句子。"""
    
    def __init__(self, min_length=15, max_length=40):
        """
        初始化切段器。
        
        Args:
            min_length (int): 弱斷句的最小字數閾值。
            max_length (int): 單句最大字數限制。超過此長度若無標點符號也會強行斷句。
        """
        self.buffer = ""
        self.min_length = min_length
        self.max_length = max_length
        # 強斷句：中文句號/驚嘆號/問號、換行、分號、英文問號/驚嘆號，以及後面有空白的英文句點
        self.strong_punctuation = re.compile(r'[。！？\n;!?]|\.\s+')
        # 弱斷句：中文逗號、英文逗號與冒號
        self.weak_punctuation = re.compile(r'[，,：:]')

    def feed(self, text: str) -> list[str]:
        """
        輸入新產生的文字片段，並回傳切分好的句子列表。
        """
        # 移去 markdown 常用標記以確保 TTS 朗讀流暢
        cleaned_text = re.sub(r'[*#_`~>]', '', text)
        self.buffer += cleaned_text
        sentences = []
        
        while True:
            # 1. 優先尋找強斷句位置
            strong_match = self.strong_punctuation.search(self.buffer)
            if strong_match:
                cut_idx = strong_match.end()
                sentence = self.buffer[:cut_idx].strip()
                self.buffer = self.buffer[cut_idx:]
                if sentence:
                    sentences.append(sentence)
                continue
            
            # 2. 如果沒有強斷句，但字數已達到弱斷句閾值，尋找弱斷句位置
            if len(self.buffer) >= self.min_length:
                weak_match = self.weak_punctuation.search(self.buffer)
                if weak_match:
                    cut_idx = weak_match.end()
                    sentence = self.buffer[:cut_idx].strip()
                    self.buffer = self.buffer[cut_idx:]
                    if sentence:
                        sentences.append(sentence)
                    continue
            
            # 3. 防禦性機制：如果緩衝區字數過長且沒有遇到任何標點符號，強行斷句
            if len(self.buffer) >= self.max_length:
                sentence = self.buffer[:self.max_length].strip()
                self.buffer = self.buffer[self.max_length:]
                if sentence:
                    sentences.append(sentence)
                continue
            
            break
            
        return sentences

    def flush(self) -> list[str]:
        """
        串流結束時，將剩餘在 buffer 中的所有文字強行輸出。
        """
        remaining = self.buffer.strip()
        self.buffer = ""
        return [remaining] if remaining else []


class WindowsMCIPlayer:
    """使用 Windows MCI (Media Control Interface) 播放 MP3 檔案的播放器。"""
    
    def __init__(self):
        self._winmm = ctypes.windll.winmm
        self._current_alias = None

    def _send_command(self, cmd: str) -> bool:
        """傳送指令給 Windows MCI。"""
        buffer = ctypes.create_unicode_buffer(256)
        res = self._winmm.mciSendStringW(cmd, buffer, 256, 0)
        if res != 0:
            err_buf = ctypes.create_unicode_buffer(256)
            self._winmm.mciGetErrorStringW(res, err_buf, 256)
            print(f"[MCI 錯誤] 指令: {cmd} | 錯誤訊息: {err_buf.value}", file=sys.stderr)
            return False
        return True

    async def play(self, file_path: str):
        """以非阻塞方式播放音檔，並在播放完畢時返回。"""
        abs_path = os.path.abspath(file_path)
        # 使用 get_running_loop()，在 async 函數中這是正確且安全的做法
        alias = f"tts_{id(self)}_{int(asyncio.get_running_loop().time() * 1000)}"
        self._current_alias = alias

        try:
            open_cmd = f'open "{abs_path}" type mpegvideo alias {alias}'
            if not self._send_command(open_cmd):
                return

            play_cmd = f'play {alias}'
            if not self._send_command(play_cmd):
                self.close(alias)
                return

            # 循環檢查播放狀態
            while self._current_alias == alias:
                status_buf = ctypes.create_unicode_buffer(64)
                self._winmm.mciSendStringW(f'status {alias} mode', status_buf, 64, 0)
                if status_buf.value != "playing":
                    break
                await asyncio.sleep(0.05)

        finally:
            self.close(alias)
            if self._current_alias == alias:
                self._current_alias = None

    def close(self, alias: str):
        """關閉 MCI 設備，釋放檔案佔用。"""
        self._send_command(f'stop {alias}')
        self._send_command(f'close {alias}')

    def stop(self):
        """立即中斷目前正在播放的音訊。"""
        if self._current_alias:
            self.close(self._current_alias)
            self._current_alias = None


class TTSStreamSession:
    """處理 LLM 串流播放語音的會話管理類別。"""
    
    def __init__(self, voice: str, rate: str, volume: str, player: WindowsMCIPlayer):
        self.voice = voice
        self.rate = rate
        self.volume = volume
        self.player = player
        
        self.segmenter = TextSegmenter()
        self.queue = asyncio.Queue()
        self.temp_files = []
        self.generation_tasks = set()
        
        # 限制最大並發生成數為 2，防止大量請求同時發送導致 API 延遲與頻寬競爭
        self.semaphore = asyncio.Semaphore(2)
        
        # 啟動背景播放排程
        self.playback_task = asyncio.create_task(self._playback_loop())

    async def input_chunk(self, text_chunk: str):
        """接收 LLM 輸出的文字串流。"""
        sentences = self.segmenter.feed(text_chunk)
        for sentence in sentences:
            # 建立一個 Future 用於保證播放順序
            future = asyncio.get_running_loop().create_future()
            # 依序放入佇列進行佔位
            await self.queue.put(future)
            # 在背景啟動並發生成任務，將 future 傳入
            task = asyncio.create_task(self._generate_and_set_future(sentence, future))
            self.generation_tasks.add(task)
            task.add_done_callback(self.generation_tasks.discard)

    async def end_of_stream(self):
        """通知串流輸入已結束，等待所有生成與播放完成。"""
        sentences = self.segmenter.flush()
        for sentence in sentences:
            # 建立一個 Future 用於保證播放順序
            future = asyncio.get_running_loop().create_future()
            # 依序放入佇列進行佔位
            await self.queue.put(future)
            # 在背景啟動並發生成任務，將 future 傳入
            task = asyncio.create_task(self._generate_and_set_future(sentence, future))
            self.generation_tasks.add(task)
            task.add_done_callback(self.generation_tasks.discard)
        
        # 1. 等待所有並發生成任務執行完畢，確保音檔都已寫入 (Future 已完成設定)
        if self.generation_tasks:
            await asyncio.gather(*self.generation_tasks, return_exceptions=True)
            
        # 2. 放入 None 作為哨兵值，告訴播放器沒有更多音訊了
        await self.queue.put(None)
        
        # 3. 等待播放任務全部完成
        if self.playback_task:
            await self.playback_task

    async def _generate_and_set_future(self, text: str, future: asyncio.Future):
        """非同步生成 TTS 音檔並將路徑設定到對應的 Future 中。"""
        if not text.strip():
            future.set_result(None)
            return
            
        temp_dir = tempfile.gettempdir()
        temp_file_path = os.path.join(temp_dir, f"tts_{uuid.uuid4().hex}.mp3")
        self.temp_files.append(temp_file_path)
        
        try:
            async with self.semaphore:
                communicate = edge_tts.Communicate(text, self.voice, rate=self.rate, volume=self.volume)
                await communicate.save(temp_file_path)
            if not future.done():
                future.set_result(temp_file_path)
        except Exception as e:
            print(f"[TTS 生成失敗] 文字: {text} | 錯誤: {e}", file=sys.stderr)
            if not future.done():
                future.set_result(None)

    async def _safe_remove(self, file_path: str):
        """安全刪除檔案，處理 Windows 上檔案可能被延遲鎖定的問題。"""
        for _ in range(5):
            try:
                if os.path.exists(file_path):
                    os.remove(file_path)
                break
            except PermissionError:
                await asyncio.sleep(0.1)
            except Exception:
                break

    async def _playback_loop(self):
        """背景播音迴圈，依序播放並清理暫存音檔。"""
        try:
            while True:
                item = await self.queue.get()
                if item is None:
                    self.queue.task_done()
                    break
                
                # 等待對應的 Future 完成（下載音檔完畢）
                file_path = await item
                
                if file_path is not None:
                    try:
                        await self.player.play(file_path)
                    except Exception as e:
                        print(f"[音訊播放失敗] 檔案: {file_path} | 錯誤: {e}", file=sys.stderr)
                    finally:
                        # 安全刪除已播放完畢的暫存檔案
                        await self._safe_remove(file_path)
                        if file_path in self.temp_files:
                            self.temp_files.remove(file_path)
                self.queue.task_done()
        except asyncio.CancelledError:
            # 被取消時，嘗試清理佇列中尚未播放的暫存音檔
            while not self.queue.empty():
                try:
                    item = self.queue.get_nowait()
                    # Future 已完成才嘗試刪除對應音檔
                    if item is not None and asyncio.isfuture(item) and item.done():
                        file_path = item.result()
                        if file_path and os.path.exists(file_path):
                            try:
                                os.remove(file_path)
                            except Exception:
                                pass
                    self.queue.task_done()  # 無論下列哪種情況都必須呼叫 task_done()
                except asyncio.QueueEmpty:
                    break

    async def stop(self):
        """立即停止播放並清除所有剩餘的暫存音檔與任務。"""
        # 取消播放任務
        if self.playback_task and not self.playback_task.done():
            self.playback_task.cancel()
            try:
                await self.playback_task
            except asyncio.CancelledError:
                pass
                
        # 停止播放器音訊
        self.player.stop()
        
        # 取消所有尚未完成的生成任務
        for task in list(self.generation_tasks):
            if not task.done():
                task.cancel()
        
        # 清理所有暫存檔案
        for file_path in list(self.temp_files):
            await self._safe_remove(file_path)
        self.temp_files.clear()


class SyncTTSStreamSession:
    """專為同步環境（如 Streamlit）設計的串流播音會話橋接器。
    在背景執行緒中維護一個 asyncio 事件循環，提供同步的 API 介面。
    """
    
    def __init__(self, voice: str, rate: str, volume: str, player: WindowsMCIPlayer):
        self.voice = voice
        self.rate = rate
        self.volume = volume
        self.player = player
        self._closed = False  # 防止 close() 被重複呼叫的旗標
        
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run_loop, daemon=True)
        self.thread.start()
        
        # 為背景執行緒建立獨立的 MCI Player，避免跟主執行緒共用同一物件導致 race condition
        self._bg_player = WindowsMCIPlayer()
        
        # 透過背景 loop 建立非同步 session 實例
        future = asyncio.run_coroutine_threadsafe(self._init_session(), self.loop)
        self.async_session = future.result()

    def _run_loop(self):
        """背景執行緒的事件循環進入點。"""
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    async def _init_session(self) -> TTSStreamSession:
        """在背景事件循環中建立非同步的 TTSStreamSession，使用獨立的 MCI Player。"""
        return TTSStreamSession(self.voice, self.rate, self.volume, self._bg_player)

    def input_chunk(self, text_chunk: str):
        """同步方法：輸入文字片段。阻塞等待直到 chunk 確實被送入佇列，避免 end_of_stream 提前追上。"""
        if self.loop.is_running():
            future = asyncio.run_coroutine_threadsafe(
                self.async_session.input_chunk(text_chunk), 
                self.loop
            )
            future.result()  # 確保 chunk 確實送出後才返回

    async def _end_of_stream_and_close(self):
        """背景結束串流並關閉會話的協程。"""
        await self.async_session.end_of_stream()
        self.close()

    def end_of_stream(self, wait=True):
        """同步方法：結束串流。
        
        Args:
            wait (bool): 是否等待播放完畢。若為 False，則在背景完成播放後自動關閉資源。
        """
        if self.loop.is_running():
            if wait:
                future = asyncio.run_coroutine_threadsafe(
                    self.async_session.end_of_stream(), 
                    self.loop
                )
                # 等待播放完畢以防主程式過早退出
                future.result()
                self.close()
            else:
                asyncio.run_coroutine_threadsafe(
                    self._end_of_stream_and_close(), 
                    self.loop
                )

    def stop(self):
        """同步方法：立即停止並清理暫存檔。"""
        if self.loop.is_running():
            future = asyncio.run_coroutine_threadsafe(
                self.async_session.stop(), 
                self.loop
            )
            try:
                future.result(timeout=1.0)
            except Exception:
                pass
            time.sleep(0.05)  # 給予短暫時間讓 MCI 徹底釋放設備
        self.close()

    def close(self):
        """關閉背景事件循環與執行緒。使用 _closed 旗標防止重複呼叫。"""
        if self._closed:
            return
        self._closed = True
        if self.loop.is_running():
            self.loop.call_soon_threadsafe(self.loop.stop)
        if self.thread.is_alive():
            self.thread.join(timeout=1.0)


class LLMSpeaker:
    """整合 TTS 生成與串流播放的主控制器物件。"""
    
    # 支援的多國語音角色對照表
    VOICES = {
        "zh": "zh-TW-HsiaoChenNeural",
        "chinese": "zh-TW-HsiaoChenNeural",
        "ja": "ja-JP-NanamiNeural",
        "japanese": "ja-JP-NanamiNeural",
        "th": "th-TH-PremwadeeNeural",
        "thai": "th-TH-PremwadeeNeural",
        "en": "en-GB-LibbyNeural",
        "english": "en-GB-LibbyNeural"
    }

    def _resolve_voice(self, voice_name: str) -> str:
        """解析語音名稱，若傳入簡寫或語言名稱則對應到完整的語音角色。"""
        if not voice_name:
            return self.voice
        return self.VOICES.get(voice_name.lower(), voice_name)
    
    def __init__(self, voice: str = "zh-TW-HsiaoChenNeural", rate: str = "+0%", volume: str = "+0%"):
        """
        初始化 Speaker。
        
        Args:
            voice (str): 預設聲音角色名稱。
            rate (str): 語速調整，例如 '+10%' 或 '-5%'。
            volume (str): 音量調整，例如 '+0%'。
        """
        # 先設定預設值，再呼叫 _resolve_voice，避免 voice 為空時 _resolve_voice 引用尚未初始化的 self.voice
        self.voice = "zh-TW-HsiaoChenNeural"
        self.voice = self._resolve_voice(voice)
        self.rate = rate
        self.volume = volume
        self.player = WindowsMCIPlayer()

    async def text_to_file(self, text: str, output_path: str, voice_name: str = None):
        """
        非串流場景：將文字合成為指定路徑的音檔。
        
        Args:
            text (str): 要合成的文字內容。
            output_path (str): 輸出音檔的路徑 (例如：output.mp3)。
            voice_name (str): 可選，覆寫預設的語音角色。
        """
        if not text.strip():
            print("[警告] 輸入文字為空，取消 TTS 生成。", file=sys.stderr)
            return
            
        # 做 markdown 的清理
        plain_text = self.markdown_to_plain_text(text)
        target_voice = self._resolve_voice(voice_name)
            
        try:
            communicate = edge_tts.Communicate(plain_text, target_voice, rate=self.rate, volume=self.volume)
            await communicate.save(output_path)
            print(f"[TTS 轉換成功] 已儲存音檔至: {output_path}")
        except Exception as e:
            print(f"[TTS 轉換失敗] 錯誤資訊: {e}", file=sys.stderr)

    def create_stream_session(self, voice_name: str = None) -> TTSStreamSession:
        """
        建立並傳回一個用於處理 LLM 串流播放的會話物件。
        
        Args:
            voice_name (str): 可選，覆寫預設的語音角色。
            
        Returns:
            TTSStreamSession: 串流播放會話。
        """
        target_voice = self._resolve_voice(voice_name)
        return TTSStreamSession(target_voice, self.rate, self.volume, self.player)

    def create_sync_stream_session(self, voice_name: str = None) -> SyncTTSStreamSession:
        """
        建立並傳回一個適用於同步環境（如 Streamlit）的串流播放會話。
        
        Args:
            voice_name (str): 可選，覆寫預設的語音角色。
            
        Returns:
            SyncTTSStreamSession: 同步串流播放會話。
        """
        target_voice = self._resolve_voice(voice_name)
        return SyncTTSStreamSession(target_voice, self.rate, self.volume, self.player)

    @staticmethod
    def markdown_to_plain_text(md_text: str) -> str:
        """將 Markdown 文字轉換為純文字以利朗讀。"""
        html = markdown.markdown(md_text)
        soup = BeautifulSoup(html, "html.parser")
        return soup.get_text()


# 為了相容於舊有的函數呼叫
async def generate_taiwan_speech(text_content: str, output_audio_path: str, voice_name: str = "zh-TW-HsiaoChenNeural"):
    """
    相容舊版本介面的非同步函數。
    """
    speaker = LLMSpeaker(voice=voice_name)
    await speaker.text_to_file(text_content, output_audio_path)