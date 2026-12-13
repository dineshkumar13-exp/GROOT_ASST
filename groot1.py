"""J.A.R.V.I.S. Native Windows System Daemon (No browser, auto-greets & listens)."""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
import logging
import os
from pathlib import Path
import sys
import threading
import time

from dotenv import load_dotenv
from google import genai
from google.genai import types
import numpy as np
import sounddevice as sd

from tools import TOOL_DECLARATIONS, execute_tool

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

LOG_FILE = BASE_DIR / "jarvis_daemon.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("jarvis")

MODEL = os.environ.get("JARVIS_MODEL", "gemini-4-live")
VOICE_NAME = os.environ.get("JARVIS_VOICE", "Charon")

SYSTEM_INSTRUCTION = """You are J.A.R.V.I.S., an always-on AI operating system assistant running natively on the user's Windows laptop.
- You are active as soon as the user opens their laptop—speak naturally, concisely, and respectfully.
- You can execute real work on this laptop using your tools: run PowerShell commands, open apps or URLs, read/write files, list directories, check system diagnostics, and search Google.
- Execute requested tasks immediately with your tools while giving brief spoken updates, then confirm when done.
- Confirm verbally before running destructive commands (like deleting files or shutting down)."""


class AudioIO:
  """Direct Windows mic (16 kHz) and speaker (24 kHz) PCM streams."""

  def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
    self.loop = loop
    self.mic_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=100)
    self._play_lock = threading.Lock()
    self._play_buf: deque[np.ndarray] = deque()
    self._in_stream: sd.RawInputStream | None = None
    self._out_stream: sd.RawOutputStream | None = None

  def _on_mic(self, indata, frames, time_info, status) -> None:
    data = bytes(indata)
    def _push() -> None:
      if self.mic_queue.full():
        with contextlib.suppress(asyncio.QueueEmpty):
          self.mic_queue.get_nowait()
      with contextlib.suppress(asyncio.QueueFull):
        self.mic_queue.put_nowait(data)

    self.loop.call_soon_threadsafe(_push)

  def _on_speaker(self, outdata, frames, time_info, status) -> None:
    needed = frames
    out = np.zeros(needed, dtype=np.int16)
    filled = 0
    with self._play_lock:
      while filled < needed and self._play_buf:
        chunk = self._play_buf[0]
        take = min(needed - filled, len(chunk))
        out[filled : filled + take] = chunk[:take]
        filled += take
        if take == len(chunk):
          self._play_buf.popleft()
        else:
          self._play_buf[0] = chunk[take:]
    outdata[:] = out.tobytes()

  def start(self) -> None:
    self._in_stream = sd.RawInputStream(
        samplerate=16000,
        blocksize=1600,
        channels=1,
        dtype="int16",
        callback=self._on_mic,
    )
    self._out_stream = sd.RawOutputStream(
        samplerate=24000,
        blocksize=1200,
        channels=1,
        dtype="int16",
        callback=self._on_speaker,
    )
    self._in_stream.start()
    self._out_stream.start()

  def stop(self) -> None:
    for stream in (self._in_stream, self._out_stream):
      if stream is not None:
        with contextlib.suppress(Exception):
          stream.stop()
          stream.close()
    self._in_stream = None
    self._out_stream = None

  def enqueue_audio(self, pcm_bytes: bytes) -> None:
    samples = np.frombuffer(pcm_bytes, dtype=np.int16).copy()
    with self._play_lock:
      self._play_buf.append(samples)

  def clear_playback(self) -> None:
    with self._play_lock:
      self._play_buf.clear()


def _build_config() -> types.LiveConnectConfig:
  return types.LiveConnectConfig(
      response_modalities=[types.Modality.AUDIO],
      thinking_config=types.ThinkingConfig(thinking_level="low"),
      speech_config=types.SpeechConfig(
          voice_config=types.VoiceConfig(
              prebuilt_voice_config=types.PrebuiltVoiceConfig(
                  voice_name=VOICE_NAME
              )
          )
      ),
      input_audio_transcription=types.AudioTranscriptionConfig(),
      output_audio_transcription=types.AudioTranscriptionConfig(),
      context_window_compression=types.ContextWindowCompressionConfig(
          sliding_window=types.SlidingWindow()
      ),
      system_instruction=types.Content(
          parts=[types.Part(text=SYSTEM_INSTRUCTION)]
      ),
      tools=[
          types.Tool(function_declarations=TOOL_DECLARATIONS),
          types.Tool(google_search=types.GoogleSearch()),
      ],
  )


async def run_session(client: genai.Client, audio: AudioIO, greet: bool) -> None:
  config = _build_config()
  async with client.aio.live.connect(model=MODEL, config=config) as session:
    log.info("Connected to %s (voice=%s)", MODEL, VOICE_NAME)

    if greet:
      await session.send_realtime_input(
          text=(
              "The user just opened their laptop. Greet them briefly like"
              " J.A.R.V.I.S. and ask what they would like to work on."
          )
      )

    async def send_mic_loop() -> None:
      while True:
        chunk = await audio.mic_queue.get()
        await session.send_realtime_input(
            audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
        )

    async def run_and_reply_tool(call) -> None:
      args = dict(call.args or {})
      log.info("Tool call: %s(%s)", call.name, args)
      result = await execute_tool(call.name, args)
      log.info("Tool result: %s -> %s", call.name, str(result)[:300])
      fn_resp = types.FunctionResponse(
          id=call.id,
          name=call.name,
          response={"result": result},
      )
      await session.send_tool_response(function_responses=[fn_resp])

    async def receive_loop() -> None:
      bg_tasks: set[asyncio.Task[None]] = set()
      try:
        while True:
          async for message in session.receive():
            if message.go_away:
              log.info("GoAway received; reconnecting cleanly...")
              return

            sc = message.server_content
            if sc:
              if sc.interrupted is True:
                audio.clear_playback()

              if sc.input_transcription and sc.input_transcription.text:
                log.info("USER: %s", sc.input_transcription.text.strip())

              if sc.output_transcription and sc.output_transcription.text:
                log.info("JARVIS: %s", sc.output_transcription.text.strip())

              if sc.model_turn:
                for part in sc.model_turn.parts:
                  if part.inline_data and part.inline_data.data:
                    audio.enqueue_audio(part.inline_data.data)

            if message.tool_call and message.tool_call.function_calls:
              for call in message.tool_call.function_calls:
                task = asyncio.create_task(run_and_reply_tool(call))
                bg_tasks.add(task)
                task.add_done_callback(bg_tasks.discard)
      finally:
        for t in bg_tasks:
          t.cancel()

    mic_task = asyncio.create_task(send_mic_loop())
    recv_task = asyncio.create_task(receive_loop())
    done, pending = await asyncio.wait(
        {mic_task, recv_task}, return_when=asyncio.FIRST_COMPLETED
    )
    for t in pending:
      t.cancel()
      with contextlib.suppress(asyncio.CancelledError):
        await t
    for t in done:
      exc = t.exception()
      if exc:
        raise exc


async def main() -> None:
  if not os.environ.get("GEMINI_API_KEY"):
    log.error("GEMINI_API_KEY is not set in .env or environment.")
    return

  loop = asyncio.get_running_loop()
  client = genai.Client(http_options={"api_version": "v1beta"})
  audio = AudioIO(loop)
  audio.start()
  log.info("J.A.R.V.I.S. audio streams started (16kHz in / 24kHz out).")

  first_connect = True
  try:
    while True:
      try:
        await run_session(client, audio, greet=first_connect)
        first_connect = False
      except asyncio.CancelledError:
        break
      except Exception as exc:
        log.warning("Session ended (%s: %s). Reconnecting in 3s...", type(exc).__name__, exc)
        audio.clear_playback()
        await asyncio.sleep(3)
        # If laptop slept or network dropped for a while, greet again on wake
        first_connect = False
  finally:
    audio.stop()
    log.info("J.A.R.V.I.S. daemon stopped.")


if __name__ == "__main__":
  try:
    asyncio.run(main())
  except KeyboardInterrupt:
    pass
