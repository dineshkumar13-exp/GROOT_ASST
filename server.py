""" GROOT Live Server — Gemini 4 Live + Windows System Control."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from google import genai
from google.genai import types

from tools import TOOL_DECLARATIONS, execute_tool

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

MODEL = os.environ.get("GROOT_MODEL", "gemini-4-live")
VOICE_NAME = os.environ.get("GROOT_VOICE", "Charon")

SYSTEM_INSTRUCTION = """You are GROOT.AssT, a sharp, calm, polite, and highly capable AI assistant running on the user's Windows laptop.
- Speak concisely in natural, conversational English (address the user respectfully, occasionally as "sir" or by name if they share it, without overdoing it).

- When asked to do work on the laptop, briefly acknowledge what you are doing and execute the appropriate tool(s) immediately, then report the outcome clearly.
- If a command could be destructive (e.g., deleting files or shutting down), confirm verbally before executing it."""

app = FastAPI(title="GROOT")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def index() -> FileResponse:
  return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
async def health() -> dict[str, Any]:
  return {
      "ok": True,
      "model": MODEL,
      "api_key_configured": bool(os.environ.get("GEMINI_API_KEY")),
  }


def _build_live_config() -> types.LiveConnectConfig:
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
          
      ],
  )


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
  async def websocket_endpoint(ws: WebSocket) -> None:
   port = os.environ.get("GROOT_PORT", "8765")
   allowed = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
   if ws.headers.get("origin") not in allowed:
    await ws.close(code=1008)
    return

  await ws.accept()
 

  if not os.environ.get("GEMINI_API_KEY"):
    await ws.send_json({
        "type": "status",
        "status": "ERROR",
        "detail": "GEMINI_API_KEY is not set. Add it to .env or your environment.",
    })
    await ws.close()
    return

  client = genai.Client(http_options={"api_version": "v1beta"})
  config = _build_live_config()
  send_lock = asyncio.Lock()

  async def safe_send_json(payload: dict[str, Any]) -> None:
    async with send_lock:
      await ws.send_json(payload)

  async def safe_send_bytes(data: bytes) -> None:
    async with send_lock:
      await ws.send_bytes(data)

  try:
    async with client.aio.live.connect(model=MODEL, config=config) as session:
      await safe_send_json({
          "type": "status",
          "status": "CONNECTED",
          "detail": f"Online ({MODEL}, voice={VOICE_NAME})",
      })

      async def run_and_reply_tool(call: Any) -> None:
        args = dict(call.args or {})
        await safe_send_json({
            "type": "tool_call",
            "name": call.name,
            "args": args,
        })
        result = await execute_tool(call.name, args)
        await safe_send_json({
            "type": "tool_result",
            "name": call.name,
            "result": result,
        })
        fn_resp = types.FunctionResponse(
            id=call.id,
            name=call.name,
            response={"result": result},
        )
        await session.send_tool_response(function_responses=[fn_resp])

      async def receive_from_gemini() -> None:
        bg_tasks: set[asyncio.Task[None]] = set()
        try:
          while True:
            async for message in session.receive():
              if message.go_away:
                await safe_send_json({
                    "type": "status",
                    "status": "DISCONNECTED",
                    "detail": f"Session refresh requested (time_left={message.go_away.time_left})",
                })
                return

              sc = message.server_content
              if sc:
                if sc.interaction_status:
                  await safe_send_json({
                      "type": "status",
                     "status": sc.interaction_status.value,
                  })

                if sc.interrupted is True:
                  await safe_send_json({"type": "interrupted"})

                if sc.input_transcription and sc.input_transcription.text:
                  await safe_send_json({
                      "type": "transcript",
                      "role": "user",
                      "text": sc.input_transcription.text,
                  })

                if sc.output_transcription and sc.output_transcription.text:
                  await safe_send_json({
                      "type": "transcript",
                      "role": "GROOT",
                      "text": sc.output_transcription.text,
                  })

                if sc.model_turn:
                  for part in sc.model_turn.parts:
                    if part.inline_data and part.inline_data.data:
                      await safe_send_bytes(part.inline_data.data)

              if message.tool_call and message.tool_call.function_calls:
                for call in message.tool_call.function_calls:
                  task = asyncio.create_task(run_and_reply_tool(call))
                  bg_tasks.add(task)
                  task.add_done_callback(bg_tasks.discard)
        finally:
          for t in bg_tasks:
            t.cancel()

      async def receive_from_browser() -> None:
        while True:
          msg = await ws.receive()
          if msg["type"] == "websocket.disconnect":
            break
          if msg.get("bytes") is not None:
            await session.send_realtime_input(
                audio=types.Blob(
                    data=msg["bytes"], mime_type="audio/pcm;rate=16000"
                )
            )
          elif msg.get("text") is not None:
            data = json.loads(msg["text"])
            kind = data.get("type")
            if kind == "text" and data.get("text"):
              await session.send_realtime_input(text=str(data["text"]))
            elif kind == "audio_end":
              await session.send_realtime_input(audio_stream_end=True)

      gemini_task = asyncio.create_task(receive_from_gemini())
      browser_task = asyncio.create_task(receive_from_browser())
      done, pending = await asyncio.wait(
          {gemini_task, browser_task}, return_when=asyncio.FIRST_COMPLETED
      )
      for t in pending:
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
          await t
      for t in done:
        exc = t.exception()
        if exc and not isinstance(exc, WebSocketDisconnect):
          raise exc

  except WebSocketDisconnect:
    pass
  except Exception as exc:
    with contextlib.suppress(Exception):
      await safe_send_json({
          "type": "status",
          "status": "ERROR",
          "detail": f"{type(exc).__name__}: {exc}",
      })


if __name__ == "__main__":
  import uvicorn

  port = int(os.environ.get("GROOT_PORT", "8765"))
  uvicorn.run("server:app", host="127.0.0.1", port=port, reload=False)
