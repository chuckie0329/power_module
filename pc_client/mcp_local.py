"""Same-user Windows pipe between the desktop and Codex's STDIO subprocess."""
from contextlib import contextmanager
import json
import struct
import sys
import time
from threading import Event, Thread

from pc_client.mcp_server import MAX_REQUEST, dispatch, rpc_error, unique_object

if sys.platform == "win32":
    import pywintypes
    import win32api
    import win32con
    import win32file
    import win32pipe
    import win32security

REPLY_LIMIT = 262144
HEADER = struct.Struct("<I")
FIRST_INSTANCE = 0x00080000
REJECT_REMOTE_CLIENTS = 0x08
SECURITY_IDENTIFICATION_QOS = 0x00110000
PEER_GONE = (109, 232, 233)


@contextmanager
def owned(handle):
    try:
        yield handle
    finally:
        handle.Close()


def user_sid():
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    with owned(token):
        return win32security.GetTokenInformation(token, win32security.TokenUser)[0]


def pipe_name():
    return r"\\.\pipe\PowerModule-MCP-v1-" + win32security.ConvertSidToStringSid(user_sid())


def security_attributes():
    sid = user_sid()
    acl = win32security.ACL()
    acl.AddAccessAllowedAce(win32security.ACL_REVISION, win32con.GENERIC_ALL, sid)
    attributes = pywintypes.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR.SetSecurityDescriptorOwner(sid, False)
    attributes.SECURITY_DESCRIPTOR.SetSecurityDescriptorDacl(True, acl, False)
    attributes.bInheritHandle = False
    return attributes


def send_frame(handle, data, limit):
    if len(data) > limit:
        raise ValueError("MCP frame is too large.")
    frame = HEADER.pack(len(data)) + data
    code, written = win32file.WriteFile(handle, frame)
    if code or written != len(frame):
        raise OSError("Incomplete MCP frame write.")


def read_frame(handle, limit, deadline, wait):
    while time.monotonic() < deadline:
        prefix, pending, _ = win32pipe.PeekNamedPipe(handle, HEADER.size)
        if len(prefix) == HEADER.size:
            size = HEADER.unpack(prefix)[0]
            if not 0 < size <= limit:
                raise ValueError("Invalid MCP frame length.")
            if pending >= HEADER.size + size:
                code, data = win32file.ReadFile(handle, HEADER.size + size)
                if code or len(data) != HEADER.size + size:
                    raise OSError("Incomplete MCP frame read.")
                return data[HEADER.size:]
        if wait():
            break
    raise TimeoutError("MCP connection timed out.")


def reply_to(raw, version, invoke):
    try:
        message = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        return rpc_error(None, -32700, "Parse error.")
    return dispatch(message, version, invoke)


def encode(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")


class LocalMcp:
    def __init__(self, version, invoke, *, name=None):
        if sys.platform != "win32":
            raise OSError("Local MCP requires Windows.")
        self.name = name or pipe_name()
        self.stop = Event()
        try:
            self.handle = win32pipe.CreateNamedPipe(
                self.name, win32pipe.PIPE_ACCESS_DUPLEX | FIRST_INSTANCE,
                win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_READMODE_BYTE | win32pipe.PIPE_NOWAIT
                | REJECT_REMOTE_CLIENTS,
                1, REPLY_LIMIT + HEADER.size, MAX_REQUEST + HEADER.size, 100,
                security_attributes())
        except pywintypes.error as error:
            raise OSError("Cannot create the same-user PowerModule pipe.") from error
        self.thread = Thread(target=self.serve, args=(version, invoke), daemon=True, name="PowerModule MCP")
        self.thread.start()

    def serve(self, version, invoke):
        with owned(self.handle):
            while not self.stop.is_set():
                try:
                    result = win32pipe.ConnectNamedPipe(self.handle, None)
                    if result not in (0, 535, None):
                        self.stop.wait(0.01)
                        continue
                except pywintypes.error as error:
                    if error.winerror == 536:  # ERROR_PIPE_LISTENING (nonblocking connect)
                        self.stop.wait(0.01)
                        continue
                    if error.winerror != 535:  # peer arrived between create/disconnect and connect
                        if error.winerror in PEER_GONE:
                            self.disconnect()
                            continue
                        return
                try:
                    raw = read_frame(self.handle, MAX_REQUEST, time.monotonic() + 1,
                                     lambda: self.stop.wait(0.01))
                    if self.stop.is_set():
                        break
                    reply = reply_to(raw, version, invoke)
                    body = encode(reply)
                    if len(body) > REPLY_LIMIT:
                        body = encode(rpc_error(reply["id"], -32603,
                                                "Response too large. For execute, check get_run."))
                    if not self.stop.is_set():
                        send_frame(self.handle, body, REPLY_LIMIT)
                        # DisconnectNamedPipe discards unread bytes. Wait for the reader to close.
                        deadline = time.monotonic() + 1
                        while not self.stop.wait(0.01) and time.monotonic() < deadline:
                            win32pipe.PeekNamedPipe(self.handle, 1)
                except (OSError, pywintypes.error, ValueError):
                    pass
                finally:
                    self.disconnect()

    def disconnect(self):
        try:
            win32pipe.DisconnectNamedPipe(self.handle)
        except pywintypes.error:
            pass

    def close(self):
        # Qt revokes the generation synchronously; avoid waiting for dispatch on the UI thread.
        self.stop.set()


def exchange(raw, *, name=None):
    name = name or pipe_name()
    deadline = time.monotonic() + 4
    while True:
        try:
            handle = win32file.CreateFile(
                name, win32con.GENERIC_READ | win32con.GENERIC_WRITE | win32con.READ_CONTROL,
                0, None, win32con.OPEN_EXISTING, SECURITY_IDENTIFICATION_QOS, None)
            break
        except pywintypes.error as error:
            # Retry opening a busy pipe only. Never resend a command after writing it.
            if error.winerror != 231 or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)
    with owned(handle):
        owner = win32security.GetSecurityInfo(
            handle, win32security.SE_KERNEL_OBJECT, win32security.OWNER_SECURITY_INFORMATION
        ).GetSecurityDescriptorOwner()
        if win32security.ConvertSidToStringSid(owner) != win32security.ConvertSidToStringSid(user_sid()):
            raise PermissionError("Unexpected PowerModule pipe owner.")
        send_frame(handle, raw, MAX_REQUEST)
        return read_frame(handle, REPLY_LIMIT, time.monotonic() + 5, lambda: time.sleep(0.01))


def stdio_loop(source, sink, transact=exchange):
    # MCP STDIO uses single-line JSON messages; only protocol bytes go to stdout.
    while raw := source.readline(MAX_REQUEST + 2):
        if not raw.endswith(b"\n") or len(raw.rstrip(b"\r\n")) > MAX_REQUEST:
            return 1
        raw = raw.rstrip(b"\r\n")
        try:
            message = json.loads(raw, object_pairs_hook=unique_object)
        except (ValueError, RecursionError):
            result = encode(rpc_error(None, -32700, "Parse error."))
        else:
            if isinstance(message, dict) and "id" not in message and message.get("jsonrpc") == "2.0":
                continue  # Stateless transport: no notification calls tools, including on errors.
            try:
                result = transact(raw)
            except Exception:
                request_id = message.get("id") if isinstance(message, dict) else None
                result = encode(rpc_error(request_id if type(request_id) in (int, str) else None, -32000,
                    "PowerModule MCP is unavailable. Check that it is running under this Windows account. "
                    "If execute was sent, check get_run with the original preview_id; do not replay."))
        if result != b"null":
            sink.write(result + b"\n")
            sink.flush()
    return 0


def redirected_stream(which, mode):
    # PyInstaller's windowed build sets sys.stdin/stdout to None, but Windows
    # retains the redirected handles inherited from Codex.
    import msvcrt
    import os
    process = win32api.GetCurrentProcess()
    original = win32api.GetStdHandle(which)
    if not original:
        raise OSError("Missing redirected MCP standard handle.")
    handle = win32api.DuplicateHandle(process, original, process, 0, False, win32con.DUPLICATE_SAME_ACCESS)
    try:
        fd = msvcrt.open_osfhandle(int(handle), os.O_BINARY | (os.O_RDONLY if mode == "rb" else os.O_WRONLY))
    except OSError:
        handle.Close()
        raise
    handle.Detach()
    return os.fdopen(fd, mode)


def stdio_main():
    if sys.platform != "win32":
        return 1
    try:
        with redirected_stream(-10, "rb") as source, redirected_stream(-11, "wb") as sink:
            return stdio_loop(source, sink)
    except (OSError, pywintypes.error):
        return 1
