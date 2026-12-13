"""Windows system control tools for J.A.R.V.I.S. (Gemini 4 Live)."""

from __future__ import annotations

import asyncio
import ctypes
from datetime import datetime
import os
from pathlib import Path
import subprocess
from typing import Any
import webbrowser

from google.genai import types

try:
  import psutil
except ImportError:
  psutil = None


TOOL_DECLARATIONS: list[types.FunctionDeclaration] = [
    types.FunctionDeclaration(
        name="run_powershell",
        description=(
            "Execute a Windows PowerShell command on the user's laptop and"
            " return stdout, stderr, and exit code."
        ),
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "command": {
                    "type": "STRING",
                    "description": "PowerShell command to execute.",
                },
                "cwd": {
                    "type": "STRING",
                    "description": "Optional working directory path.",
                },
            },
            "required": ["command"],
        },
    ),
    types.FunctionDeclaration(
        name="open_app_or_url",
        description=(
            "Open a Windows application (e.g., notepad, calc, code, explorer),"
            " file path, or http/https URL on the laptop."
        ),
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "target": {
                    "type": "STRING",
                    "description": "Application name, file path, or URL.",
                }
            },
            "required": ["target"],
        },
    ),
    types.FunctionDeclaration(
        name="read_file_text",
        description="Read text contents from a local file on the laptop.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "File path to read."},
                "max_chars": {
                    "type": "INTEGER",
                    "description": "Maximum characters to return (default 8000).",
                },
            },
            "required": ["path"],
        },
    ),
    types.FunctionDeclaration(
        name="write_file_text",
        description=(
            "Write or append text content to a local file on the laptop."
        ),
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "path": {
                    "type": "STRING",
                    "description": "Destination file path.",
                },
                "content": {
                    "type": "STRING",
                    "description": "Text content to write.",
                },
                "append": {
                    "type": "BOOLEAN",
                    "description": "Append instead of overwriting (default false).",
                },
            },
            "required": ["path", "content"],
        },
    ),
    types.FunctionDeclaration(
        name="list_directory",
        description="List files and folders inside a directory on the laptop.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "path": {
                    "type": "STRING",
                    "description": "Directory path (defaults to current working directory).",
                }
            },
        },
    ),
    types.FunctionDeclaration(
        name="get_system_status",
        description=(
            "Return current local time, CPU usage, memory usage, disk space,"
            " and battery status of the laptop."
        ),
        behavior="NON_BLOCKING",
        parameters={"type": "OBJECT", "properties": {}},
    ),
]


def _run_powershell_sync(command: str, cwd: str | None = None) -> dict[str, Any]:
  work_dir = os.path.expanduser(cwd) if cwd else None
  proc = subprocess.run(
      ["powershell", "-NoProfile", "-Command", command],
      cwd=work_dir,
      capture_output=True,
      text=True,
      timeout=30,
  )
  return {
      "returncode": proc.returncode,
      "stdout": proc.stdout[-4000:],
      "stderr": proc.stderr[-2000:],
  }


def _open_app_or_url_sync(target: str) -> dict[str, Any]:
  cleaned = target.strip()
  if cleaned.startswith(("http://", "https://")):
    webbrowser.open(cleaned)
    return {"opened": cleaned, "kind": "url"}

  expanded = os.path.expandvars(os.path.expanduser(cleaned))
  if os.path.exists(expanded):
    os.startfile(expanded)
    return {"opened": expanded, "kind": "path"}

  subprocess.Popen(
      ["cmd", "/c", "start", "", cleaned],
      stdout=subprocess.DEVNULL,
      stderr=subprocess.DEVNULL,
  )
  return {"opened": cleaned, "kind": "app"}


def _read_file_sync(path: str, max_chars: int = 8000) -> dict[str, Any]:
  p = Path(os.path.expandvars(os.path.expanduser(path)))
  if not p.is_file():
    return {"error": f"File not found: {p}"}
  text = p.read_text(encoding="utf-8", errors="replace")
  truncated = len(text) > max_chars
  return {
      "path": str(p),
      "content": text[:max_chars],
      "truncated": truncated,
      "total_chars": len(text),
  }


def _write_file_sync(
    path: str, content: str, append: bool = False
) -> dict[str, Any]:
  p = Path(os.path.expandvars(os.path.expanduser(path)))
  p.parent.mkdir(parents=True, exist_ok=True)
  mode = "a" if append else "w"
  with p.open(mode, encoding="utf-8") as f:
    f.write(content)
  return {"path": str(p), "bytes_written": len(content.encode("utf-8")), "append": append}


def _list_directory_sync(path: str = ".") -> dict[str, Any]:
  p = Path(os.path.expandvars(os.path.expanduser(path or ".")))
  if not p.is_dir():
    return {"error": f"Directory not found: {p}"}
  entries = []
  for item in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:100]:
    entries.append({
        "name": item.name,
        "type": "dir" if item.is_dir() else "file",
    })
  return {"path": str(p.resolve()), "entries": entries}


def _get_system_status_sync() -> dict[str, Any]:
  info: dict[str, Any] = {
      "local_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
      "cwd": os.getcwd(),
  }
  if psutil is None:
    return info

  vm = psutil.virtual_memory()
  disk = psutil.disk_usage(os.path.abspath(os.sep))
  info.update({
      "cpu_percent": psutil.cpu_percent(interval=0.2),
      "ram_percent": vm.percent,
      "ram_used_gb": round(vm.used / (1024**3), 2),
      "ram_total_gb": round(vm.total / (1024**3), 2),
      "disk_percent": disk.percent,
  })
  battery = psutil.sensors_battery()
  if battery is not None:
    info["battery_percent"] = battery.percent
    info["power_plugged"] = battery.power_plugged
  return info


def _ask_user(message: str) -> bool:
  # Yes/No popup on top of other windows, "No" selected by default
  flags = 0x04 | 0x30 | 0x100 | 0x40000
  answer = ctypes.windll.user32.MessageBoxW(None, message, "JARVIS wants permission", flags)
  return answer == 6  # 6 means Yes


async def execute_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
  """Run a named tool off the event loop and return a JSON-serializable dict."""
  try:
    if name in ("run_powershell", "write_file_text", "open_app_or_url"):
      details = str(args)
      if len(details) > 1000:
        details = details[:1000] + " ... (cut off, click No if unsure)"
      if not await asyncio.to_thread(_ask_user, f"{name}\n\n{details}"):
        return {"error": "The user said no."}

    if name == "run_powershell":
      return await asyncio.to_thread(
          _run_powershell_sync,
          str(args.get("command", "")),
          args.get("cwd"),
      )
    if name == "open_app_or_url":
      return await asyncio.to_thread(
          _open_app_or_url_sync, str(args.get("target", ""))
      )
    if name == "read_file_text":
      return await asyncio.to_thread(
          _read_file_sync,
          str(args.get("path", "")),
          int(args.get("max_chars", 8000)),
      )
    if name == "write_file_text":
      return await asyncio.to_thread(
          _write_file_sync,
          str(args.get("path", "")),
          str(args.get("content", "")),
          bool(args.get("append", False)),
      )
    if name == "list_directory":
      return await asyncio.to_thread(
          _list_directory_sync, str(args.get("path", "."))
      )
    if name == "get_system_status":
      return await asyncio.to_thread(_get_system_status_sync)
    return {"error": f"Unknown tool: {name}"}
  except Exception as exc:
    return {"error": f"{type(exc).__name__}: {exc}"}
