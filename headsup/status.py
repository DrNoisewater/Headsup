"""Tiny status page: http://<server>:8080  (and /health for Portainer/uptime checks)."""

from __future__ import annotations

import html
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .engine import Engine, mins


def _rows(engine: Engine) -> list[dict]:
    out = []
    for key, place in engine.cfg.places.items():
        c = engine.state.latest.get(key)
        row = {"place": place.name, "error": engine.state.errors.get(key)}
        if c:
            b = c.best
            row.update(checked=c.when.strftime("%a %I:%M %p"), minutes=mins(b.travel_s),
                       normal=mins(c.normal_s), extra=c.excess_min, via=b.via,
                       normal_from=c.normal_source,
                       holdup=(f"{b.holdups[0].what} on {b.holdups[0].road}" if b.holdups else ""))
        out.append(row)
    return out


def serve(engine: Engine, port: int):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path.startswith("/health"):
                ok = engine.state.fail_streak < 10
                body = json.dumps({"ok": ok, "last_ok": engine.state.last_ok.isoformat() if engine.state.last_ok else None})
                return self._send(200 if ok else 503, body, "application/json")
            if self.path.startswith("/api"):
                return self._send(200, json.dumps(_rows(engine)), "application/json")
            trs = []
            for r in _rows(engine):
                e = html.escape
                if "minutes" in r:
                    flag = "slow" if r["extra"] >= engine.cfg.settings.alert_minutes else ""
                    trs.append(f"<tr class='{flag}'><td>{e(r['place'])}</td><td>{r['minutes']} min</td>"
                               f"<td>{r['normal']} min <small>({e(r['normal_from'])})</small></td>"
                               f"<td>{r['extra']:+d}</td><td>{e(r['via'])}</td><td>{e(r['holdup'])}</td>"
                               f"<td>{e(r['checked'])}</td></tr>")
                else:
                    trs.append(f"<tr><td>{e(r['place'])}</td><td colspan=6>"
                               f"{e(r['error'] or 'not checked yet (only checks during watch hours)')}</td></tr>")
            page = f"""<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>Headsup</title><style>
body{{font:15px system-ui;margin:16px;background:#111;color:#eee}} table{{border-collapse:collapse;width:100%}}
td,th{{padding:8px;border-bottom:1px solid #333;text-align:left}} .slow td{{color:#ffb347}} small{{color:#888}}
</style><h2>Headsup</h2><table><tr><th>Place</th><th>Now</th><th>Normal</th><th>Extra</th><th>Via</th>
<th>Holdup</th><th>Checked</th></tr>{''.join(trs)}</table>"""
            return self._send(200, page, "text/html; charset=utf-8")

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
