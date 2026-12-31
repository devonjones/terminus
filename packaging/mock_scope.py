"""A pretend telescope on port 32323 (Alpaca) that takes its time to park.

    python packaging/mock_scope.py [<seconds the stow takes> [<address to listen on>]]

Listens on 127.0.0.1 unless told otherwise. To try a real shutdown, run it on
another computer: the one shutting down would take it along.

Prints a line when a park starts and when the arm is stowed. Moves nothing.
"""

import json
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STOW_S = float(sys.argv[1]) if len(sys.argv) > 1 else 20.0
HOST = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1"
utc = time.gmtime()
STATE = {
    "rightascension": 3.0,
    "declination": 30.0,
    "tracking": True,
    "alignmentmode": 2,
    "slewing": False,
    "sitelatitude": 40.0,
    # Where it is midnight now, so the Sun never blocks the park.
    "sitelongitude": (-15.0 * (utc.tm_hour + utc.tm_min / 60) + 180) % 360 - 180,
}


def stow():
    time.sleep(STOW_S)
    STATE["declination"] = -90.0
    print(f"mock scope: stowed {time.strftime('%X')}", flush=True)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def answer(self, value=None):
        body = json.dumps({"Value": value, "ErrorNumber": 0}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.answer(STATE.get(urllib.parse.urlparse(self.path).path.split("/")[-1], 0))

    def do_PUT(self):
        form = self.rfile.read(int(self.headers["Content-Length"])).decode()
        form = dict(urllib.parse.parse_qsl(form))
        what = self.path.split("/")[-1]
        if what == "slewtocoordinatesasync":
            STATE["rightascension"] = float(form["RightAscension"])
            STATE["declination"] = float(form["Declination"])
        elif what == "park":
            print(f"mock scope: parking {time.strftime('%X')}", flush=True)
            threading.Thread(target=stow, daemon=True).start()
        self.answer()


if __name__ == "__main__":
    print("mock scope: ready", flush=True)
    ThreadingHTTPServer((HOST, 32323), Handler).serve_forever()
