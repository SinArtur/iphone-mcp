"""Local IPC between the visible iPhone window and stdio MCP clients."""
import json
import socket
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = ROOT / ".session"


class PhoneError(Exception):
    pass


def request(action, **args):
    try:
        port, token = json.loads(STATE.read_text("utf-8"))
        with socket.create_connection(("127.0.0.1", int(port)), timeout=2) as sock:
            sock.settimeout(15)
            data = json.dumps([token, action, args]).encode() + b"\n"
            sock.sendall(data)
            with sock.makefile("rb") as f:
                reply = json.loads(f.readline(12_000_000))
    except (ValueError, OSError, TypeError) as e:
        raise PhoneError("Окно iPhone недоступно. Запустите «Экран iPhone» и нажмите «Подключить».") from e
    if "error" in reply:
        raise PhoneError(reply["error"])
    return reply["result"]
