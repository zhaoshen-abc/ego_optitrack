# -*- coding: utf-8 -*-
"""极简 WebSocket 服务：广播 + 命令分发（无第三方依赖）。"""
import base64
import hashlib
import json
import socket
import socketserver
import struct
import threading

from .util import log


def ws_pack(payload):
    n = len(payload)
    if n < 126:
        head = bytes([0x81, n])
    elif n < 65536:
        head = bytes([0x81, 126]) + struct.pack(">H", n)
    else:
        head = bytes([0x81, 127]) + struct.pack(">Q", n)
    return head + payload


class Client(object):
    def __init__(self, sock):
        self.sock = sock
        self.lock = threading.Lock()
        self.alive = True

    def send_bytes(self, data):
        if not self.alive:
            return
        try:
            with self.lock:
                self.sock.sendall(data)
        except Exception:
            self.alive = False

    def send(self, obj):
        payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_bytes(ws_pack(payload))

    def close(self):
        self.alive = False
        try:
            self.sock.close()
        except Exception:
            pass


class Hub(object):
    """客户端集合 + 广播。"""

    clients = []
    lock = threading.Lock()

    @classmethod
    def add(cls, client):
        with cls.lock:
            cls.clients.append(client)

    @classmethod
    def remove(cls, client):
        with cls.lock:
            if client in cls.clients:
                cls.clients.remove(client)

    @classmethod
    def broadcast(cls, obj):
        with cls.lock:
            clients = list(cls.clients)
        if not clients:
            return
        data = ws_pack(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        dead = []
        for c in clients:
            c.send_bytes(data)
            if not c.alive:
                dead.append(c)
        for c in dead:
            cls.remove(c)


    @classmethod
    def remove_by_socket(cls, sock):
        with cls.lock:
            keep = []
            for c in cls.clients:
                if c.sock is sock:
                    c.alive = False
                else:
                    keep.append(c)
            cls.clients = keep


class _WSHandler(socketserver.BaseRequestHandler):
    command_handler = None

    def handle(self):
        sock = self.request
        sock.settimeout(None)
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = sock.recv(4096)
                if not chunk:
                    return
                data += chunk
                if len(data) > 65536:
                    return
            headers = {}
            for line in data.split(b"\r\n")[1:]:
                if b":" in line:
                    k, v = line.split(b":", 1)
                    headers[k.strip().lower()] = v.strip()
            key = headers.get(b"sec-websocket-key", b"")
            accept = base64.b64encode(hashlib.sha1(
                key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest()).decode()
            sock.sendall((
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                "Sec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
            client = Client(sock)
            Hub.add(client)
            self._loop(sock, client)
        except Exception:
            pass
        finally:
            Hub.remove_by_socket(sock) if hasattr(Hub, "remove_by_socket") else None
            try:
                sock.close()
            except Exception:
                pass

    def _loop(self, sock, client):
        buf = b""
        while True:
            while len(buf) < 2:
                chunk = sock.recv(65536)
                if not chunk:
                    return
                buf += chunk
            b1, b2 = buf[0], buf[1]
            opcode = b1 & 0x0F
            masked = b2 & 0x80
            n = b2 & 0x7F
            pos = 2
            if n == 126:
                while len(buf) < 4:
                    buf += sock.recv(65536)
                n = struct.unpack(">H", buf[2:4])[0]
                pos = 4
            elif n == 127:
                while len(buf) < 10:
                    buf += sock.recv(65536)
                n = struct.unpack(">Q", buf[2:10])[0]
                pos = 10
            need = pos + (4 if masked else 0) + n
            while len(buf) < need:
                buf += sock.recv(65536)
            mask = buf[pos:pos + 4] if masked else None
            body = buf[pos + (4 if masked else 0):need]
            buf = buf[need:]
            if opcode == 0x8:
                return
            if opcode == 0x9:
                client.send_bytes(bytes([0x8A, len(body)]) + body)
                continue
            if opcode not in (0x1, 0x2):
                continue
            if masked:
                body = bytes(b ^ mask[i % 4] for i, b in enumerate(body))
            try:
                msg = json.loads(body.decode("utf-8"))
            except Exception:
                continue
            try:
                type(self).command_handler(client, msg)
            except Exception as e:
                log("命令处理失败:", repr(e))


def start_ws(ports, command_handler):
    """在可用端口上启动 WS 服务，返回实际端口。"""
    _WSHandler.command_handler = command_handler
    for port in ports:
        try:
            server = socketserver.ThreadingTCPServer(("127.0.0.1", port), _WSHandler)
            server.daemon_threads = True
            server.allow_reuse_address = True
            threading.Thread(target=server.serve_forever, daemon=True).start()
            return port
        except OSError:
            continue
    raise RuntimeError("WS 端口全部被占用: %s" % ports)
