"""
Douyin ToolBox - GUI Launcher
Double-click to run. Start/Stop with one click.
Zero extra dependencies (tkinter + standard library only).
"""
import os
import sys
import json
import time
import signal
import subprocess
import threading
import webbrowser
import tkinter as tk
from tkinter import ttk, scrolledtext
from pathlib import Path

BASE_DIR = Path(__file__).parent
SERVER_SCRIPT = BASE_DIR / "server.py"
VENV_PYTHON = BASE_DIR / "venv" / "Scripts" / "python.exe"
PORT = 8765
URL = f"http://127.0.0.1:{PORT}"
LAN_URL = f"http://192.168.2.3:{PORT}"

server_process = None


# ---------------------------------------------------------------------------
# Log helper
# ---------------------------------------------------------------------------
def log(msg: str):
    text_widget.insert(tk.END, msg + "\n")
    text_widget.see(tk.END)


# ---------------------------------------------------------------------------
# Setup venv & deps
# ---------------------------------------------------------------------------
def ensure_venv() -> bool:
    if VENV_PYTHON.exists():
        return True
    log("[Setup] Creating virtual environment ...")
    try:
        subprocess.run(
            [sys.executable, "-m", "venv", str(BASE_DIR / "venv")],
            check=True,
            capture_output=True,
            text=True,
            cwd=str(BASE_DIR),
        )
        log("[Setup] venv created.")
        return True
    except subprocess.CalledProcessError as e:
        log("[Error] Failed to create venv: " + e.stderr)
        return False


def ensure_deps() -> bool:
    try:
        r = subprocess.run(
            [str(VENV_PYTHON), "-c", "import fastapi"],
            capture_output=True,
            cwd=str(BASE_DIR),
        )
        if r.returncode == 0:
            return True
    except Exception:
        pass
    log("[Setup] Installing fastapi + uvicorn ...")
    try:
        subprocess.run(
            [str(VENV_PYTHON), "-m", "pip", "install", "fastapi", "uvicorn", "-q"],
            check=True,
            capture_output=True,
            text=True,
            cwd=str(BASE_DIR),
        )
        log("[Setup] Dependencies installed.")
        return True
    except subprocess.CalledProcessError as e:
        log("[Error] pip install failed: " + (e.stderr or str(e)))
        return False


# ---------------------------------------------------------------------------
# Start / Stop
# ---------------------------------------------------------------------------
def start_server():
    global server_process
    if server_process and server_process.poll() is None:
        log("[Info] Server is already running.")
        return

    if not ensure_venv():
        return
    if not ensure_deps():
        return

    log(f"[Start] Launching server on {URL}  (LAN: {LAN_URL}) ...")
    try:
        server_process = subprocess.Popen(
            [str(VENV_PYTHON), "-m", "uvicorn", "server:app",
             "--host", "0.0.0.0", "--port", str(PORT)],
            cwd=str(BASE_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except Exception as e:
        log("[Error] Failed to start: " + str(e))
        update_status()
        return

    # Read output in background thread
    def reader():
        assert server_process
        for line in server_process.stdout:
            line = line.strip()
            if line:
                log("[Server] " + line)
        server_process.wait()
        root.after(0, update_status)

    threading.Thread(target=reader, daemon=True).start()

    # Wait a moment then open browser
    def open_browser():
        time.sleep(1.5)
        webbrowser.open(URL)
        log("[Info] Browser opened.")

    threading.Thread(target=open_browser, daemon=True).start()

    update_status()


def stop_server():
    global server_process
    if not server_process or server_process.poll() is not None:
        log("[Info] Server is not running.")
        update_status()
        return

    log("[Stop] Terminating server ...")
    try:
        server_process.terminate()
        try:
            server_process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server_process.kill()
            server_process.wait(timeout=3)
    except Exception as e:
        log("[Error] " + str(e))
    server_process = None
    log("[Stop] Server stopped.")
    update_status()


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------
def update_status():
    running = server_process and server_process.poll() is None
    status_var.set("ONLINE - " + URL if running else "OFFLINE")
    status_label.config(
        foreground="#34c759" if running else "#999999",
        background="#e8f5e9" if running else "#f5f5f5",
    )
    btn_start.config(state=tk.DISABLED if running else tk.NORMAL)
    btn_stop.config(state=tk.NORMAL if running else tk.DISABLED)


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------
root = tk.Tk()
root.title("Douyin ToolBox")
root.geometry("580x460")
root.resizable(True, True)
root.minsize(460, 340)

# Style
style = ttk.Style()
style.theme_use("clam")
style.configure("TButton", font=("Segoe UI", 11), padding=8)
style.configure("Title.TLabel", font=("Segoe UI", 18, "bold"))
style.configure("Status.TLabel", font=("Segoe UI", 12))

main_frame = ttk.Frame(root, padding=16)
main_frame.pack(fill=tk.BOTH, expand=True)

# Title row
title_row = ttk.Frame(main_frame)
title_row.pack(fill=tk.X, pady=(0, 8))
ttk.Label(title_row, text="Douyin  ToolBox", style="Title.TLabel").pack(side=tk.LEFT)

# Status badge
status_var = tk.StringVar(value="OFFLINE")
status_label = tk.Label(
    main_frame, textvariable=status_var, font=("Segoe UI", 12, "bold"),
    fg="#999999", bg="#f5f5f5", padx=12, pady=4, borderwidth=0,
)
status_label.pack(anchor=tk.W, pady=(0, 12))

# Button row
btn_frame = ttk.Frame(main_frame)
btn_frame.pack(fill=tk.X, pady=(0, 8))

btn_start = ttk.Button(btn_frame, text="START", command=start_server)
btn_start.pack(side=tk.LEFT, padx=(0, 10))

btn_stop = ttk.Button(btn_frame, text="STOP", command=stop_server)
btn_stop.pack(side=tk.LEFT)
btn_stop.config(state=tk.DISABLED)

# Info
info_frame = ttk.Frame(main_frame)
info_frame.pack(fill=tk.X, pady=4)
ttk.Label(info_frame, text="Port: " + str(PORT) + "  |  URL: " + URL, font=("Segoe UI", 9)).pack(side=tk.LEFT)

# Log area
log_frame = ttk.LabelFrame(main_frame, text="Log", padding=4)
log_frame.pack(fill=tk.BOTH, expand=True, pady=(12, 0))

text_widget = scrolledtext.ScrolledText(
    log_frame, wrap=tk.WORD, font=("Consolas", 9),
    bg="#1e1e1e", fg="#d4d4d4", insertbackground="#d4d4d4",
    relief=tk.FLAT, borderwidth=0,
)
text_widget.pack(fill=tk.BOTH, expand=True)

# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------
def on_close():
    stop_server()
    root.destroy()


root.protocol("WM_DELETE_WINDOW", on_close)

# Auto-start
root.after(500, start_server)

update_status()
root.mainloop()
