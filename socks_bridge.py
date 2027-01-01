#!/usr/bin/env python3
"""Local SOCKS5 bridge -> egress HTTP CONNECT proxy (for telegram-bot-api).
Listens 127.0.0.1:1080. Proxy creds from env HTTPS_PROXY, never logged."""
import base64, os, socket, struct, threading, urllib.parse

u = urllib.parse.urlparse(os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or "")
PROXY_HOST = socket.gethostbyname(u.hostname)
PROXY_PORT = u.port or 3128
AUTH = ""
if u.username:
    cred = f"{urllib.parse.unquote(u.username)}:{urllib.parse.unquote(u.password or '')}"
    AUTH = "Proxy-Authorization: Basic " + base64.b64encode(cred.encode()).decode() + "\r\n"

def pipe(a, b):
    try:
        while True:
            data = a.recv(65536)
            if not data: break
            b.sendall(data)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try: s.shutdown(socket.SHUT_RDWR)
            except OSError: pass

def handle(c):
    try:
        ver, n = c.recv(2)
        c.recv(n)
        c.sendall(b"\x05\x00")
        head = c.recv(4)
        if len(head) < 4 or head[1] != 1:
            c.close(); return
        atyp = head[3]
        if atyp == 1:
            host = socket.inet_ntoa(c.recv(4))
        elif atyp == 3:
            ln = c.recv(1)[0]; host = c.recv(ln).decode()
        elif atyp == 4:
            host = socket.inet_ntop(socket.AF_INET6, c.recv(16))
        else:
            c.close(); return
        port = struct.unpack(">H", c.recv(2))[0]
        up = socket.create_connection((PROXY_HOST, PROXY_PORT), timeout=15)
        up.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n{AUTH}\r\n".encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = up.recv(4096)
            if not chunk: raise OSError("proxy closed")
            resp += chunk
        if b" 200" not in resp.split(b"\r\n")[0]:
            c.sendall(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00"); c.close(); up.close(); return
        c.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
        threading.Thread(target=pipe, args=(c, up), daemon=True).start()
        pipe(up, c)
    except Exception:
        try: c.close()
        except OSError: pass

srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", 1080)); srv.listen(64)
print("socks bridge on 127.0.0.1:1080", flush=True)
while True:
    conn, _ = srv.accept()
    threading.Thread(target=handle, args=(conn,), daemon=True).start()
