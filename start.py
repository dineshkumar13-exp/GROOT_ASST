import os, socket, sys, threading, time
from pathlib import Path

folder = Path(__file__).resolve().parent
os.chdir(folder)
if sys.stdout is None:  # pythonw has no console, so write to a log file
    sys.stdout = sys.stderr = open("jarvis_web.log", "a", encoding="utf-8", buffering=1)

def server_is_up():
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", 8765)) == 0

def open_window():
    for _ in range(60):
        if server_is_up():
            break
        time.sleep(0.5)
    os.startfile("msedge", arguments="--app=http://127.0.0.1:8765")

if server_is_up():
    open_window()
else:
    threading.Thread(target=open_window).start()
    import uvicorn
    import server
    uvicorn.run(server.app, host="127.0.0.1", port=8765)
