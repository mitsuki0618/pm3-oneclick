# -*- coding: utf-8 -*-
"""
PM3 一键工具
一个给 Proxmark3 Easy ( Iceman 固件 ) 用的中文图形界面：
一键读卡+破解、读卡信息、全频扫描、浏览 Dump、一键写卡、自定义命令。

原理：本工具不直接操作串口，而是控制 Proxmark Studio（官方 GUI，内置不兼容外部客户端的
Iceman 客户端库）。启动 Proxmark Studio 时打开 WebView2 的调试端口，再通过调试协议
(CDP) 调用它暴露的命令接口。所以不需要安装编译环境，也不需要额外的 pm3 客户端。
"""
import os
import sys
import re
import json
import time
import base64
import socket
import struct
import queue
import threading
import subprocess
import urllib.request

APP_TITLE = "PM3 一键工具 · Proxmark3 Easy"
CDP_PORT = 9223
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")


def find_studio_exe(cfg=None):
    """找 Proxmark Studio 的 proxmark-studio.exe：
       1) config.json 里的 exe  2) 脚本同目录  3) 常见安装位置
       找不到返回 None（调用方会让用户选择文件）。"""
    cands = []
    if cfg and cfg.get("exe"):
        cands.append(cfg["exe"])
    here = os.path.dirname(os.path.abspath(__file__))
    cands.append(os.path.join(here, "proxmark-studio.exe"))
    home = os.path.expanduser("~")
    local = os.environ.get("LOCALAPPDATA", "")
    cands += [
        os.path.join(home, "Downloads", "ProxmarkStudio", "app", "proxmark-studio.exe"),
        os.path.join(home, "Downloads", "ProxmarkStudio", "proxmark-studio.exe"),
        os.path.join(local, "Programs", "Proxmark Studio", "proxmark-studio.exe"),
        os.path.join(local, "ProxmarkStudio", "app", "proxmark-studio.exe"),
        os.path.join(os.environ.get("PROGRAMFILES", ""), "Proxmark Studio", "proxmark-studio.exe"),
        os.path.join(os.environ.get("PROGRAMFILES(X86)", ""), "Proxmark Studio", "proxmark-studio.exe"),
        r"C:\ProxmarkStudio\app\proxmark-studio.exe",
    ]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


# ---------------------------------------------------------------------------
# 最小 WebSocket 客户端（只用标准库）
# ---------------------------------------------------------------------------
class MiniWS:
    def __init__(self, host, port, path, timeout=10):
        self.sock = socket.create_connection((host, port), timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed")
            buf += chunk
        head, rest = buf.split(b"\r\n\r\n", 1)
        if b"101" not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError("WebSocket handshake failed: " + head[:120].decode("latin1"))
        self.buf = rest

    def _read_exact(self, n, timeout=None):
        old = self.sock.gettimeout()
        if timeout is not None:
            self.sock.settimeout(timeout)
        try:
            while len(self.buf) < n:
                chunk = self.sock.recv(65536)
                if not chunk:
                    raise ConnectionError("WebSocket closed")
                self.buf += chunk
            out, self.buf = self.buf[:n], self.buf[n:]
            return out
        finally:
            self.sock.settimeout(old)

    def send_text(self, text):
        data = text.encode("utf-8")
        hdr = bytearray([0x81])
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        mask = os.urandom(4)
        hdr += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(hdr) + masked)

    def recv_text(self, timeout=10):
        while True:
            b0, b1 = self._read_exact(2, timeout)
            opcode = b0 & 0x0F
            fin = b0 & 0x80
            masked = b1 & 0x80
            ln = b1 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read_exact(2, timeout))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read_exact(8, timeout))[0]
            mask = self._read_exact(4, timeout) if masked else None
            payload = self._read_exact(ln, timeout) if ln else b""
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x9:  # ping
                self._send_pong(payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                raise ConnectionError("WebSocket closed by peer")
            if opcode in (0x1, 0x2, 0x0):
                if fin:
                    return payload.decode("utf-8", "replace")
                # 分片
                parts = [payload]
                while True:
                    fb0, fb1 = self._read_exact(2, timeout)
                    fln = fb1 & 0x7F
                    if fln == 126:
                        fln = struct.unpack(">H", self._read_exact(2, timeout))[0]
                    elif fln == 127:
                        fln = struct.unpack(">Q", self._read_exact(8, timeout))[0]
                    parts.append(self._read_exact(fln, timeout) if fln else b"")
                    if fb0 & 0x80:
                        break
                return b"".join(parts).decode("utf-8", "replace")

    def _send_pong(self, payload):
        hdr = bytearray([0x8A, 0x80 | len(payload)])
        mask = os.urandom(4)
        hdr += mask
        self.sock.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 与 Proxmark Studio 的桥
# ---------------------------------------------------------------------------
class BridgeError(Exception):
    pass


class Bridge:
    def __init__(self, cdp_port=CDP_PORT):
        self.cdp_port = cdp_port
        self.ws = None
        self._id = 0
        self._lock = threading.RLock()
        self._env_ready = False

    # ---- CDP ----
    def _ws_url(self):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.cdp_port}/json", timeout=3) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:
            return None
        for t in data:
            if t.get("type") == "page" and "tauri" in (t.get("url") or ""):
                return t.get("webSocketDebuggerUrl")
        for t in data:
            if t.get("type") == "page":
                return t.get("webSocketDebuggerUrl")
        return None

    def is_up(self):
        return self._ws_url() is not None

    def open(self, force=False):
        with self._lock:
            if self.ws is not None and not force:
                return
            url = self._ws_url()
            if not url:
                raise BridgeError("没有找到 Proxmark Studio 的调试端口（%d）" % self.cdp_port)
            m = re.match(r"ws://([^:/]+):(\d+)(/.*)$", url)
            if not m:
                raise BridgeError("调试地址异常: " + url)
            self.ws = MiniWS(m.group(1), int(m.group(2)), m.group(3))
            self._id = 0
            self._env_ready = False

    def close(self):
        with self._lock:
            if self.ws is not None:
                self.ws.close()
                self.ws = None

    def evaluate(self, expr, wait=True, timeout=120):
        """执行页面里的 JS，返回 result.value（字符串 / 对象 / None）"""
        with self._lock:
            self.open()
            self._id += 1
            mid = self._id
            self.ws.send_text(json.dumps({
                "id": mid, "method": "Runtime.evaluate",
                "params": {"expression": expr, "awaitPromise": wait, "returnByValue": True},
            }))
            t0 = time.time()
            while True:
                left = timeout - (time.time() - t0)
                if left <= 0:
                    raise BridgeError("页面执行超时")
                msg = json.loads(self.ws.recv_text(timeout=max(left, 0.5)))
                if msg.get("id") != mid:
                    continue
                res = msg.get("result", {})
                if "exceptionDetails" in res:
                    exc = res["exceptionDetails"]
                    txt = json.dumps(exc.get("exception", exc.get("text", "")), ensure_ascii=False)
                    raise BridgeError("页面异常: " + txt[:300])
                r = res.get("result", {})
                if r.get("type") == "undefined":
                    return None
                return r.get("value")

    def _invoke_sync(self, method, args=None, timeout=120):
        args_js = json.dumps(args or {}, ensure_ascii=False)
        expr = (
            "(async()=>{try{ return {ok:true, v: await window.__TAURI_INTERNALS__.invoke(%s, %s)}; }"
            " catch(e){ return {ok:false, e: String(e && e.message ? e.message : e)}; } })()"
            % (json.dumps(method), args_js)
        )
        r = self.evaluate(expr, wait=True, timeout=timeout)
        if not isinstance(r, dict):
            raise BridgeError("页面返回异常: %r" % (r,))
        if not r.get("ok"):
            raise BridgeError(r.get("e") or "未知错误")
        return r.get("v")

    # ---- 插件封装 ----
    def ensure_env(self):
        if self._env_ready:
            return
        val = self.evaluate(r"""
(async()=>{
 const U = window.__pm3ui = window.__pm3ui || {log: []};
 if (!U.listening) {
   try {
     await window.__TAURI_INTERNALS__.invoke('plugin:event|listen', {
       event: 'proxmark3://output', target: { kind: 'Any' },
       handler: window.__TAURI_INTERNALS__.transformCallback(ev => {
         (window.__pm3ui.log = window.__pm3ui.log || []).push(ev.payload.chunk);
       })
     });
     U.listening = true;
   } catch(e) { U.listeningErr = String(e); }
 }
 return JSON.stringify({listening: !!U.listening, err: U.listeningErr || null});
})()
""", wait=True, timeout=20)
        d = json.loads(val) if isinstance(val, str) else {"listening": False, "err": "bad"}
        if not d.get("listening"):
            raise BridgeError("注册输出监听失败: %s" % d.get("err"))
        self._env_ready = True

    def status(self):
        return self._invoke_sync("plugin:proxmark3|status")

    def connect(self, port):
        return self._invoke_sync("plugin:proxmark3|connect", {"port": port}, timeout=60)

    def disconnect(self):
        return self._invoke_sync("plugin:proxmark3|disconnect", {}, timeout=60)

    def run_stream(self, command, on_chunk=None, timeout=1800):
        """运行一条 pm3 命令，边跑边回调输出；返回 (output_text, error_text_or_None)"""
        with self._lock:
            self.ensure_env()
            start_expr = (
                "(()=>{ const U = window.__pm3ui; U.log = []; U.done = false; U.res = null; U.err = null;"
                " window.__TAURI_INTERNALS__.invoke('plugin:proxmark3|execute_stream', {command: %s})"
                " .then(r => { U.res = r; }).catch(e => { U.err = String(e && e.message ? e.message : e); })"
                " .then(() => { U.done = true; });"
                " return 'started'; })()" % json.dumps(command, ensure_ascii=False)
            )
            self.evaluate(start_expr, wait=False, timeout=20)

            out = []
            idx = 0
            error = None
            t0 = time.time()
            while True:
                if time.time() - t0 > timeout:
                    error = "命令执行超时"
                    break
                time.sleep(0.25)
                poll = (
                    "(function(){ const U = window.__pm3ui || {};"
                    " return JSON.stringify({d: !!U.done, e: U.err || null,"
                    " l: (U.log || []).slice(%d)}); })()" % idx
                )
                raw = self.evaluate(poll, wait=True, timeout=30)
                d = json.loads(raw) if isinstance(raw, str) else {}
                chunks = d.get("l") or []
                if chunks:
                    idx += len(chunks)
                    text = "".join(chunks)
                    out.append(text)
                    if on_chunk:
                        try:
                            on_chunk(text)
                        except Exception:
                            pass
                if d.get("d"):
                    error = d.get("e")
                    break
            return "".join(out), error


# ---------------------------------------------------------------------------
# 启动 / 接管 Proxmark Studio
# ---------------------------------------------------------------------------
def list_com_ports():
    ports = []
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM")
        i = 0
        while True:
            try:
                name, value, _ = winreg.EnumValue(key, i)
                ports.append(value)
                i += 1
            except OSError:
                break
        winreg.CloseKey(key)
    except Exception:
        pass
    ports = sorted(set(ports), key=lambda s: (len(s), s))
    return ports


def _proc_running(name="proxmark-studio.exe"):
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq " + name, "/NH"],
                             capture_output=True, timeout=15,
                             creationflags=0x08000000).stdout or b""
        return name.lower().encode() in out.lower()
    except Exception:
        return False


def _kill_app():
    try:
        subprocess.run(["taskkill", "/F", "/IM", "proxmark-studio.exe"],
                       capture_output=True, timeout=15, creationflags=0x08000000)
    except Exception:
        pass
    for _ in range(20):
        if not _proc_running():
            return
        time.sleep(0.2)


def launch_app(exe_path, cdp_port=CDP_PORT):
    env = os.environ.copy()
    env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = "--remote-debugging-port=%d" % cdp_port
    # 让客户端把 ~/.proxmark3 放在应用自己的目录（和 GUI 手动启动时一致）
    env.pop("HOME", None)
    return subprocess.Popen([exe_path], cwd=os.path.dirname(exe_path), env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, close_fds=True,
                            creationflags=0x00000008 | 0x00000200)


def wait_cdp(bridge, timeout=40):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if bridge.is_up():
            try:
                bridge.open()
                return True
            except Exception:
                pass
        time.sleep(0.5)
    return False


def dump_dirs():
    """Proxmark Studio 里的客户端把 dump 存在这里（base 就是客户端的“~”）"""
    dirs = []
    ad = os.environ.get("APPDATA")
    if ad:
        base = os.path.join(ad, "com.rfidresearchgroup.proxmarkstudio")
        dirs.append(base)
        dirs.append(os.path.join(base, ".proxmark3", "dumps"))
    home = os.path.expanduser("~")
    dirs.append(os.path.join(home, ".proxmark3", "dumps"))
    return dirs


def list_dumps():
    files = []
    seen = set()
    for d in dump_dirs():
        if not os.path.isdir(d):
            continue
        for name in os.listdir(d):
            p = os.path.join(d, name)
            if os.path.isfile(p) and os.path.splitext(name)[1].lower() in (".bin", ".eml") and "dump" in name.lower():
                if p not in seen:
                    seen.add(p)
                    files.append(p)
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return files


ERR_HINTS = {
    -3: "设备不支持这个操作",
    -4: "等待设备回应超时（卡可能没放稳，或者设备卡住了）",
    -7: "和卡通信失败（卡可能被拿开了）",
    -8: "和设备通信出错",
    -10: "命令失败，最常见是没有检测到卡、或者卡类型不对",
    -21: "命令执行失败",
    -22: "部分成功：有数据块没读出来（多半是某个扇区的权限不允许读），已经读到的数据照样保存了",
}


def err_hint(err):
    m = re.search(r"status\s+(-\d+)", err or "")
    if m:
        return ERR_HINTS.get(int(m.group(1)))
    return None


def ansi_strip(s):
    return re.sub(r"\x1b\[[0-9;]*m", "", s or "")


def restore_block_status(out):
    """解析 hf mf restore 的逐块输出，返回 (ok_blocks, bad_blocks) 两个集合。
       同一块先 ( fail ) 后 ( ok ) 的算成功（key B 试错后换 key A 是正常的）。"""
    ok, bad = set(), set()
    for line in ansi_strip(out).splitlines():
        mm = re.search(r"\]\s+(\d+)\s+\|.*\|\s*\(\s*(ok|fail)\s*\)", line)
        if not mm:
            continue
        blk = int(mm.group(1))
        if mm.group(2) == "ok":
            ok.add(blk)
        else:
            bad.add(blk)
    return ok, (bad - ok)


def _hex_norm(s):
    return re.sub(r"[^0-9A-Fa-f]", "", s or "").upper()


def load_dump_blocks(path):
    """读 dump（.bin/.eml 或 .json），返回 (uid, sectors)：
       sectors = [(扇区号, [块 hex(32 字符) 或 None, ...]), ...]
       1K 卡 = 16 个扇区 × 4 块；4K 卡 = 32 个 ×4 块 + 8 个 ×16 块。"""
    blocks = {}
    uid = ""
    js = None
    if path.lower().endswith(".json"):
        js = path
    else:
        cand = os.path.splitext(path)[0] + ".json"
        if os.path.isfile(cand):
            js = cand
    if js:
        try:
            with open(js, "r", encoding="utf-8") as f:
                d = json.load(f)
            for k, v in (d.get("blocks") or {}).items():
                try:
                    idx = int(k)
                except Exception:
                    continue
                h = _hex_norm(v)
                if len(h) == 32:
                    blocks[idx] = h
            uid = (d.get("Card") or {}).get("UID") or ""
        except Exception:
            blocks = {}
    if not blocks:
        with open(path, "rb") as f:
            raw = f.read()
        if path.lower().endswith(".eml"):
            lines = [l.strip() for l in raw.decode("utf-8", "ignore").splitlines() if l.strip()]
            for i, l in enumerate(lines):
                h = _hex_norm(l)
                if len(h) == 32:
                    blocks[i] = h
        else:
            for i in range(len(raw) // 16):
                blocks[i] = raw[i * 16:(i + 1) * 16].hex().upper()
    if not uid and 0 in blocks:
        uid = blocks[0][:8]
    total = (max(blocks) + 1) if blocks else 0
    sectors = []
    s, idx = 0, 0
    while idx < total:
        n = 4 if s < 32 else 16
        sectors.append((s, [blocks.get(idx + i) for i in range(n)]))
        idx += n
        s += 1
    return uid, sectors


def is_value_block(h):
    """按 MIFARE Classic 值块格式判断（value + ~value + value + addr + ~addr + addr）"""
    try:
        b = bytes.fromhex(h)
    except Exception:
        return False
    if len(b) != 16:
        return False
    if any((a ^ 0xFF) != c for a, c in zip(b[0:4], b[4:8])):
        return False
    if b[8:12] != b[0:4]:
        return False
    return b[12] == b[14] and b[13] == (b[12] ^ 0xFF)


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------
def main():
    import tkinter as tk
    from tkinter import ttk, messagebox, scrolledtext, filedialog

    cfg = load_config()
    exe_path = find_studio_exe(cfg)

    br = Bridge(CDP_PORT)
    ui_q = queue.Queue()
    state = {"busy": False, "connected_port": None, "dumps": []}

    root = tk.Tk()
    root.title(APP_TITLE)
    root.geometry("1000x780")
    root.minsize(860, 600)
    try:
        root.tk.call("tk", "scaling", 1.25)
    except Exception:
        pass

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass
    style.configure(".", font=("Microsoft YaHei UI", 10))
    style.configure("TButton", padding=(10, 6))
    style.configure("Big.TButton", font=("Microsoft YaHei UI", 11, "bold"), padding=(14, 10))
    style.configure("Status.TLabel", font=("Microsoft YaHei UI", 10, "bold"))
    style.configure("Hint.TLabel", foreground="#666")

    nb = ttk.Notebook(root)
    nb.pack(fill="both", expand=True, padx=0, pady=(6, 0))
    tab_main = ttk.Frame(nb)
    tab_data = ttk.Frame(nb)
    nb.add(tab_main, text="  操作台  ")
    nb.add(tab_data, text="  卡数据  ")

    frm_top = ttk.Frame(tab_main, padding=(12, 10, 12, 4))
    frm_top.pack(fill="x")
    lbl_status = ttk.Label(frm_top, text="● 未连接", style="Status.TLabel", foreground="#a33")
    lbl_status.pack(side="left")
    btn_disconnect = ttk.Button(frm_top, text="断开", command=lambda: do_async(action_disconnect))
    btn_disconnect.pack(side="right", padx=(6, 0))
    btn_connect = ttk.Button(frm_top, text="连接", command=lambda: do_async(action_connect))
    btn_connect.pack(side="right", padx=(6, 0))
    ports = list_com_ports()
    cmb_port = ttk.Combobox(frm_top, values=ports, width=10, state="readonly")
    cmb_port.set(cfg.get("port") or ("COM8" if "COM8" in ports else (ports[-1] if ports else "COM8")))
    cmb_port.pack(side="right", padx=(6, 0))
    ttk.Label(frm_top, text="端口:").pack(side="right", padx=(20, 0))

    # 快捷操作
    frm_act = ttk.LabelFrame(tab_main, text="快捷操作", padding=(12, 10))
    frm_act.pack(fill="x", padx=12, pady=(8, 4))
    act_row = ttk.Frame(frm_act)
    act_row.pack(fill="x")

    def big_button(text, cmd):
        b = ttk.Button(act_row, text=text, style="Big.TButton", command=cmd)
        b.pack(side="left", padx=(0, 8))
        return b

    btn_read = big_button("① 一键读卡 + 破解", lambda: do_async(action_autopwn))
    btn_info = big_button("卡信息", lambda: do_async(lambda: action_cmd("hf mf info", "读取卡信息")))
    btn_scan = big_button("全频扫描", lambda: do_async(lambda: action_cmd("hf search", "全频扫描")))
    btn_uid = big_button("读 UID / 密码区自检", lambda: do_async(lambda: action_cmd("hf mf mad", "MAD 检查")))
    ttk.Label(frm_act, text="提示：一键读卡+破解 针对 MIFARE Classic 门禁卡/水卡，需要把卡贴在天线上。",
              style="Hint.TLabel").pack(anchor="w", pady=(8, 0))

    # Dump 列表
    frm_dump = ttk.LabelFrame(tab_main, text="Dump 文件（读出来的卡数据）", padding=(12, 10))
    frm_dump.pack(fill="x", padx=12, pady=(4, 4))
    lb = tk.Listbox(frm_dump, height=5, activestyle="none", font=("Consolas", 10))
    lb.pack(side="left", fill="both", expand=True)
    dump_side = ttk.Frame(frm_dump)
    dump_side.pack(side="right", fill="y", padx=(10, 0))
    restore_var = tk.BooleanVar(value=False)
    ttk.Checkbutton(dump_side, text="回写模式(restore)", variable=restore_var).pack(anchor="w")
    ttk.Label(dump_side, text="默认 = 写魔术卡/CUID卡", style="Hint.TLabel").pack(anchor="w", pady=(0, 6))
    btn_write = ttk.Button(dump_side, text="② 一键写卡 →", style="Big.TButton",
                           command=lambda: do_async(action_write))
    btn_write.pack(fill="x", pady=(0, 6))
    side_row = ttk.Frame(dump_side)
    side_row.pack(fill="x")
    ttk.Button(side_row, text="刷新", width=6, command=lambda: refresh_dumps()).pack(side="left")
    ttk.Button(side_row, text="查看数据", width=8, command=lambda: open_selected_data()).pack(side="left", padx=(4, 0))
    ttk.Button(side_row, text="打开文件夹", width=10, command=lambda: open_dump_dir()).pack(side="left", padx=(4, 0))
    ttk.Button(side_row, text="删除", width=6, command=lambda: do_async(action_delete_dump)).pack(side="left", padx=(4, 0))

    # 日志
    frm_log = ttk.LabelFrame(tab_main, text="输出日志", padding=(8, 6))
    frm_log.pack(fill="both", expand=True, padx=12, pady=(4, 4))
    txt = scrolledtext.ScrolledText(frm_log, height=12, font=("Consolas", 10), wrap="word",
                                    state="disabled", bg="#111", fg="#ddd",
                                    insertbackground="#ddd")
    txt.pack(fill="both", expand=True)

    # 自定义命令
    frm_cmd = ttk.Frame(tab_main, padding=(12, 2, 12, 4))
    frm_cmd.pack(fill="x")
    ttk.Label(frm_cmd, text="自定义命令:").pack(side="left")
    ent_cmd = ttk.Entry(frm_cmd, font=("Consolas", 11))
    ent_cmd.pack(side="left", fill="x", expand=True, padx=(6, 6))
    ent_cmd.insert(0, "hf mf")
    ent_cmd.bind("<Return>", lambda e: do_async(action_custom))
    btn_send = ttk.Button(frm_cmd, text="发送", command=lambda: do_async(action_custom))
    btn_send.pack(side="right")

    lbl_foot = ttk.Label(tab_main, text="", style="Hint.TLabel", padding=(12, 0, 12, 8))
    lbl_foot.pack(fill="x")

    # ===== 「卡数据」页：像手机 MCT 的转储编辑器那样，按扇区看数据 =====
    dtop = ttk.Frame(tab_data, padding=(12, 10, 12, 4))
    dtop.pack(fill="x")
    ttk.Label(dtop, text="选择 Dump：").pack(side="left")
    cmb_dump = ttk.Combobox(dtop, state="readonly", width=44)
    cmb_dump.pack(side="left", padx=(6, 6))
    ttk.Button(dtop, text="刷新", command=lambda: refresh_dumps()).pack(side="left")
    ttk.Label(dtop, text="（在「操作台」里双击 Dump 也能直接跳到这里）",
              style="Hint.TLabel").pack(side="left", padx=(10, 0))

    dtext_frame = ttk.Frame(tab_data, padding=(12, 4, 12, 4))
    dtext_frame.pack(fill="both", expand=True)
    dtext = tk.Text(dtext_frame, font=("Consolas", 11), wrap="none",
                    bg="#fffdf7", fg="#222", relief="flat", state="disabled",
                    padx=10, pady=8)
    dtext.pack(side="left", fill="both", expand=True)
    dsb_y = ttk.Scrollbar(dtext_frame, orient="vertical", command=dtext.yview)
    dsb_y.pack(side="right", fill="y")
    dsb_x = ttk.Scrollbar(tab_data, orient="horizontal", command=dtext.xview)
    dsb_x.pack(fill="x", padx=12)
    dtext.configure(yscrollcommand=dsb_y.set, xscrollcommand=dsb_x.set)
    dtext.tag_configure("sector", foreground="#00796b", font=("Microsoft YaHei UI", 10, "bold"))
    dtext.tag_configure("uid", foreground="#7b1fa2")
    dtext.tag_configure("key", foreground="#2e7d32")
    dtext.tag_configure("acl", foreground="#c86400")
    dtext.tag_configure("val", foreground="#b8860b")
    dtext.tag_configure("idx", foreground="#999999")
    dtext.tag_configure("note", foreground="#666666")

    dlegend = ttk.Label(tab_data, padding=(12, 0, 12, 8),
                        text="图例：UID & 厂家信息（紫） | 值块（黄） | 密钥A（绿） | 密钥B（绿） | 访问控制（橙）   "
                             "每行开头灰色是块号（0x 十六进制）")
    dlegend.pack(fill="x")

    # ---------------- 工具函数 ----------------
    def log(text, clear=False):
        if not text:
            return
        txt.configure(state="normal")
        if clear:
            txt.delete("1.0", "end")
        # 去掉 ANSI 颜色码
        clean = re.sub(r"\x1b\[[0-9;]*m", "", text)
        txt.insert("end", clean)
        txt.see("end")
        txt.configure(state="disabled")

    def set_status(connected, port=None):
        if connected:
            lbl_status.configure(text="● 已连接 %s" % port, foreground="#2a7")
            state["connected_port"] = port
        else:
            lbl_status.configure(text="● 未连接", foreground="#a33")
            state["connected_port"] = None

    def set_busy(busy):
        st = "disabled" if busy else "normal"
        for b in (btn_connect, btn_disconnect, btn_read, btn_info, btn_scan, btn_uid, btn_write, btn_send):
            try:
                b.configure(state=st)
            except Exception:
                pass

    def foot(text):
        lbl_foot.configure(text=text)

    def do_async(fn):
        if state["busy"]:
            return
        state["busy"] = True
        set_busy(True)

        def runner():
            try:
                fn()
            except BridgeError as e:
                ui_q.put(("log", "\n[错误] %s\n" % e))
            except Exception as e:
                ui_q.put(("log", "\n[错误] %r\n" % (e,)))
            finally:
                ui_q.put(("done", None))

        threading.Thread(target=runner, daemon=True).start()

    def pump():
        try:
            while True:
                kind, payload = ui_q.get_nowait()
                if kind == "log":
                    log(payload)
                elif kind == "status":
                    set_status(*payload)
                elif kind == "foot":
                    foot(payload)
                elif kind == "dumps":
                    refresh_listing_ui(payload)
                elif kind == "done":
                    state["busy"] = False
                    set_busy(False)
        except queue.Empty:
            pass
        root.after(80, pump)

    def render_dump(uid, sectors):
        dtext.configure(state="normal")
        dtext.delete("1.0", "end")
        if uid:
            dtext.insert("end", "卡 UID：%s    共 %d 个扇区\n\n" % (uid, len(sectors)), ("note",))
        else:
            dtext.insert("end", "（空文件）\n", ("note",))
        for s, blocks in sectors:
            dtext.insert("end", "扇区 %d\n" % s, ("sector",))
            for i, h in enumerate(blocks):
                # 块号：1K 卡 s*4+i；4K 卡 0-31 扇区 s*4+i，32-39 扇区 128+(s-32)*16+i
                blk_no = (s * 4 + i) if s < 32 else (128 + (s - 32) * 16 + i)
                dtext.insert("end", "%02X  " % blk_no, ("idx",))
                if h is None:
                    dtext.insert("end", "-- 未读取 --\n", ("note",))
                    continue
                last = (i == len(blocks) - 1)
                if last:
                    # 扇区尾块：6 字节密钥 A | 4 字节访问控制 | 6 字节密钥 B
                    dtext.insert("end", h[:12], ("key",))
                    dtext.insert("end", h[12:20], ("acl",))
                    dtext.insert("end", h[20:], ("key",))
                elif s == 0 and i == 0:
                    dtext.insert("end", h, ("uid",))       # UID + 厂家信息
                elif is_value_block(h):
                    dtext.insert("end", h, ("val",))       # 值块
                else:
                    dtext.insert("end", h)
                dtext.insert("end", "\n")
            dtext.insert("end", "\n")
        dtext.configure(state="disabled")

    def load_data_view(path):
        state["data_path"] = path
        try:
            uid, sectors = load_dump_blocks(path)
        except Exception as e:
            dtext.configure(state="normal")
            dtext.delete("1.0", "end")
            dtext.insert("end", "读取失败：%r\n" % (e,))
            dtext.configure(state="disabled")
            return
        render_dump(uid, sectors)

    def update_data_combo(files, select_path=None):
        state["data_files"] = list(files)
        cmb_dump["values"] = [os.path.basename(p) for p in files]
        cur = -1
        if select_path and select_path in files:
            cur = files.index(select_path)
        elif state.get("data_path") in files:
            cur = files.index(state["data_path"])
        elif files:
            cur = 0
        if cur >= 0:
            cmb_dump.current(cur)
            load_data_view(files[cur])
        else:
            state["data_path"] = None
            dtext.configure(state="normal")
            dtext.delete("1.0", "end")
            dtext.insert("end", "还没有 Dump 文件。先去「操作台」点「① 一键读卡 + 破解」。\n", ("note",))
            dtext.configure(state="disabled")

    def on_combo_select(_ev=None):
        i = cmb_dump.current()
        files = state.get("data_files") or []
        if 0 <= i < len(files):
            load_data_view(files[i])

    cmb_dump.bind("<<ComboboxSelected>>", on_combo_select)

    def open_selected_data():
        sel = lb.curselection()
        if not sel:
            return
        idx = sel[0]
        if idx >= len(state["dumps"]):
            return
        p = state["dumps"][idx]
        files = state.get("data_files") or []
        if p in files:
            cmb_dump.current(files.index(p))
        load_data_view(p)
        nb.select(tab_data)

    lb.bind("<Double-Button-1>", lambda e: open_selected_data())

    def refresh_listing_ui(files):
        state["dumps"] = files
        lb.delete(0, "end")
        for p in files:
            size = os.path.getsize(p) / 1024.0
            lb.insert("end", "%-46s %6.1f KB" % (os.path.basename(p), size))
        update_data_combo(files)

    def refresh_dumps():
        ui_q.put(("dumps", list_dumps()))
        foot("Dump 文件夹: " + " ; ".join(d for d in dump_dirs() if os.path.isdir(d)))

    def open_dump_dir():
        for d in dump_dirs():
            if os.path.isdir(d):
                os.startfile(d)
                return
        d = dump_dirs()[0]
        os.makedirs(d, exist_ok=True)
        os.startfile(d)

    # ---------------- 动作 ----------------
    def ensure_session(port):
        """必要时启动/接管 Proxmark Studio，并把端口接到 PM3"""
        nonlocal exe_path
        if not br.is_up():
            ui_q.put(("log", "未检测到可控的 Proxmark Studio，正在启动…\n"))
            if _proc_running():
                ui_q.put(("log", "正在重启已有窗口（需要以调试方式启动才能控制）…\n"))
            _kill_app()
            if not exe_path or not os.path.isfile(exe_path):
                exe_path = find_studio_exe(load_config())
            if not exe_path or not os.path.isfile(exe_path):
                ui_q.put(("log", "请选择 Proxmark Studio 的 proxmark-studio.exe 位置…\n"))
                exe_path = filedialog.askopenfilename(
                    title="选择 proxmark-studio.exe",
                    filetypes=[("Proxmark Studio 可执行文件", "proxmark-studio.exe"), ("可执行文件", "*.exe")])
            if not exe_path or not os.path.isfile(exe_path):
                raise BridgeError("找不到 Proxmark Studio。请把它放在本工具同目录，或在 config.json 里填写 exe 路径。")
            cfg2 = load_config()
            cfg2["exe"] = exe_path
            save_config(cfg2)
            launch_app(exe_path, CDP_PORT)
            if not wait_cdp(br, 40):
                raise BridgeError("Proxmark Studio 启动超时，没等到调试端口")
            ui_q.put(("log", "Proxmark Studio 已就绪。\n"))
        br.open()
        br.ensure_env()
        st = br.status()
        if not st.get("open"):
            ui_q.put(("log", "正在连接 %s …\n" % port))
            st = br.connect(port)
        if not st.get("open"):
            raise BridgeError("连接 %s 失败" % port)
        ui_q.put(("log", "已连接 %s。\n" % st.get("port", port)))
        ui_q.put(("status", (True, st.get("port", port))))

    def action_connect():
        port = cmb_port.get().strip() or "COM8"
        ensure_session(port)
        foot("已连接 %s" % port)
        cfg2 = load_config()
        cfg2["port"] = port
        save_config(cfg2)
        refresh_dumps()

    def action_disconnect():
        br.open()
        br.disconnect()
        ui_q.put(("status", (False,)))
        ui_q.put(("log", "已断开。\n"))
        foot("已断开")

    def run_pm3(command, title):
        port = cmb_port.get().strip() or "COM8"
        ensure_session(port)
        ui_q.put(("log", "\n> %s\n" % command))
        ui_q.put(("foot", "正在执行：%s" % command))

        def on_chunk(t):
            ui_q.put(("log", t))

        out, err = br.run_stream(command, on_chunk)
        if err:
            ui_q.put(("log", "\n[命令返回错误] %s\n" % err))
            h = err_hint(err)
            if h:
                ui_q.put(("log", "[提示] %s\n" % h))
        if not (out or "").strip() and not err:
            ui_q.put(("log", "\n[提示] 命令没有产生任何输出——天线上可能没有卡，或卡没贴稳。\n"))
        ui_q.put(("foot", "%s 完成" % title))
        ui_q.put(("dumps", list_dumps()))
        return out, err

    def action_cmd(command, title):
        run_pm3(command, title)

    def action_autopwn():
        port = cmb_port.get().strip() or "COM8"
        ensure_session(port)
        if not messagebox.askokcancel(
                "一键读卡 + 破解",
                "请把要读的卡贴在 PM3 天线上（卡不要移动）。\n\n"
                "适用于 MIFARE Classic 门禁卡 / 水卡 / 校园卡，\n"
                "破解并读出全部数据可能需要 1~5 分钟。\n\n点【确定】开始。"):
            return
        out, err = run_pm3("hf mf autopwn", "一键读卡+破解")
        m = re.search(r"([A-Za-z]:[^\r\n]*?\.(?:bin|eml))", out or "")
        partial = ("PARTIAL" in (out or "").upper()) or ("status -22" in (err or ""))
        if m:
            if partial:
                messagebox.showwarning(
                    "部分完成",
                    "读到了大部分数据（有少数数据块没权限读，不影响大多数门禁卡使用）。\n\n"
                    "数据文件：\n%s\n\n可以直接在下面列表里选中它点「一键写卡」。" % m.group(1))
            else:
                messagebox.showinfo("完成", "读卡完成，数据文件：\n%s" % m.group(1))
        elif err:
            messagebox.showwarning("未完成", "没能读出这张卡。\n\n常见原因：卡不是 MIFARE Classic、\n或者卡没有贴稳、或者需要先多试几次。\n\n详见下方日志。")

    def action_write():
        sel = lb.curselection()
        if not sel:
            messagebox.showinfo("一键写卡", "请先在下面的 Dump 列表里选一个文件。")
            return
        idx = sel[0]
        if idx >= len(state["dumps"]):
            return
        path = state["dumps"][idx]
        mode_restore = bool(restore_var.get())
        tip = ("请把【目标空白卡/魔术卡】放在天线上。\n\n" if not mode_restore
               else "请把【原卡或同 UID 卡】放在天线上（restore 回写模式）。\n\n")
        if not messagebox.askokcancel("一键写卡", tip + "要写入的数据文件：\n%s\n\n点【确定】开始。" % os.path.basename(path)):
            return
        qpath = path.replace("\\", "/")
        keyfile = path.replace("-dump", "-key")
        keyarg = (' -k "%s"' % keyfile.replace("\\", "/")) if os.path.isfile(keyfile) else ""

        def restore_cmd():
            return 'hf mf restore -f "%s"%s' % (qpath, keyarg)

        def do_restore(tag, tries=3):
            """跑 restore，返回 (ok_set, bad_set, err)。有失败块会自动重试几次。"""
            ok, bad, err = set(), set(), None
            for i in range(tries):
                out, err = run_pm3(restore_cmd(), "%s%s" % (tag, "" if i == 0 else " 重试%d" % i))
                ok, bad = restore_block_status(out)
                if not ok or not bad:
                    break
            return ok, bad, err

        if mode_restore:
            ok, bad, err = do_restore("一键写卡(restore)")
            if (not err) and ok and not bad:
                messagebox.showinfo("完成", "写卡成功：全部 %d 个块都写进去了。\n请把卡拿去试用一下。" % len(ok))
            elif ok:
                messagebox.showwarning(
                    "写卡部分完成",
                    "有 %d 个块没写进去（块号：%s）。\n\n"
                    "多半是中途没读到卡（卡没放稳）。把卡贴稳后再点一次「一键写卡」即可，整卡会重写。"
                    % (len(bad), ", ".join(str(x) for x in sorted(bad))))
            else:
                messagebox.showwarning("写卡失败", "一个块都没写进去，详见下方日志。")

            return

        # 普通模式：自动依次试两种魔术卡后门，再试 CUID/gen2 的普通写卡
        ok_kind = None
        partial = None
        out, err = run_pm3('hf mf cload -f "%s"' % qpath, "写卡(gen1a)")
        if not err:
            ok_kind = "gen1a 魔术卡"
        if not ok_kind:
            out, err = run_pm3('hf mf cload --gdm -f "%s"' % qpath, "写卡(GDM)")
            if not err:
                ok_kind = "GDM 魔术卡"
        if not ok_kind:
            ok, bad, err = do_restore("写卡(CUID/gen2 restore)")
            if (not err) and ok and not bad:
                ok_kind = "CUID / gen2 卡（restore 方式）"
            elif ok:
                partial = bad

        if ok_kind:
            messagebox.showinfo("完成", "写卡成功（方式：%s）。\n请把卡拿去试用一下。" % ok_kind)
        elif partial:
            messagebox.showwarning(
                "写卡部分完成",
                "大部分块已写入，但有 %d 个块没写进去（块号：%s）。\n\n"
                "多半是中途没读到卡（卡没放稳）。把卡贴稳后再点一次「② 一键写卡 →」即可，整卡会重写。"
                % (len(partial), ", ".join(str(x) for x in sorted(partial))))
        else:
            messagebox.showwarning(
                "写卡失败",
                "三种方式都失败了（gen1a / GDM / CUID）。\n\n"
                "常见原因：\n"
                "  1. 卡没贴稳或不在天线上\n"
                "  2. 这张不是魔术卡（普通卡不能改数据）\n"
                "  3. 卡是 USCUID / FUID 等特殊衍生物，或已被锁死（UFUID）\n\n"
                "可以先点「卡信息」看卡在不在；仍不行的话把日志发我。")

    def action_delete_dump():
        sel = lb.curselection()
        if not sel:
            return
        idx = sel[0]
        if idx >= len(state["dumps"]):
            return
        path = state["dumps"][idx]
        if messagebox.askyesno("删除", "确定删除这个 Dump 文件吗？\n%s" % os.path.basename(path)):
            try:
                os.remove(path)
                ui_q.put(("log", "已删除 %s\n" % path))
            except Exception as e:
                ui_q.put(("log", "删除失败: %s\n" % e))
            refresh_dumps()

    def action_custom():
        cmd = ent_cmd.get().strip()
        if not cmd:
            return
        run_pm3(cmd, "自定义命令")

    # ---------------- 启动 ----------------
    def on_close():
        try:
            br.close()
        except Exception:
            pass
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    refresh_dumps()
    root.after(80, pump)
    if "--data" in sys.argv:
        nb.select(tab_data)

    # 启动后自动连接
    def startup():
        try:
            action_connect()
        except Exception as e:
            ui_q.put(("log", "[启动] %s\n" % e))

    threading.Thread(target=startup, daemon=True).start()
    root.mainloop()


if __name__ == "__main__":
    main()
