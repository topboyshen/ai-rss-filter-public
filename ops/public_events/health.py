"""Local liveness check, no public routes or user identity needed."""
import http.client
import socket
class Local(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(8)
        self.sock.connect("/io/events.sock")
conn = Local("localhost")
conn.request("GET", "/_ready")
r = conn.getresponse()
if r.status != 204 or r.getheader("X-Event-Reader") != "public-events-v1":
    raise SystemExit(1)
