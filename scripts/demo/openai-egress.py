"""Bounded CONNECT tunnel to the official OpenAI TLS endpoint only. No TLS inspection."""
import select
import socket
import socketserver
import threading
import time

MAX_CONNECTIONS = threading.BoundedSemaphore(8)


def destination(line):
    return line == b'CONNECT api.openai.com:443 HTTP/1.1'


class Tunnel(socketserver.BaseRequestHandler):
    def handle(self):
        if not MAX_CONNECTIONS.acquire(blocking=False):
            return
        try:
            self.tunnel()
        except (OSError, ValueError):
            pass  # No credentials, headers or model content in logs.
        finally:
            MAX_CONNECTIONS.release()

    def tunnel(self):
        self.request.settimeout(10)
        headers = b''
        while b'\r\n\r\n' not in headers:
            chunk = self.request.recv(1024)
            if not chunk:
                return
            headers += chunk
            if len(headers) > 8192:
                return
        head, tail = headers.split(b'\r\n\r\n', 1)
        if not destination(head.split(b'\r\n', 1)[0]) or tail:
            self.request.sendall(b'HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
            return
        with socket.create_connection(('api.openai.com', 443), timeout=10) as upstream:
            upstream.settimeout(10)
            self.request.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
            deadline = time.monotonic() + 300
            peers = (self.request, upstream)
            while time.monotonic() < deadline:
                readable, _, _ = select.select(peers, (), (), min(10, max(0, deadline - time.monotonic())))
                for source in readable:
                    data = source.recv(65536)
                    if not data:
                        return
                    target = upstream if source is self.request else self.request
                    target.sendall(data)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == '__main__':
    with Server(('0.0.0.0', 8080), Tunnel) as server:
        server.serve_forever()
