"""Run with Python 3.11+: python -B run_board.py. Defaults to local demo."""
import argparse
import json
import os
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener
from dispatch_core import Board, Conflict

HERE=Path(__file__).resolve().parent
SESSION=os.environ.get("MEOWAI_NEON_SESSION_ID")

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

class NeonBridge:
    def __init__(self):
        # Intentionally fixed to the existing isolated, loopback-only bridge.
        token_path = os.environ.get("MEOWAI_PILOT_ROLE_FILE")
        if not token_path or not SESSION:
            raise RuntimeError("Configure MEOWAI_PILOT_ROLE_FILE and MEOWAI_NEON_SESSION_ID for the isolated bridge.")
        tokens=Path(token_path)
        self._token=json.loads(tokens.read_text(encoding="utf-8-sig"))["leader"]
        if self.call("/api/v1/me") != {"role":"leader","mode":"bridge"}:
            raise RuntimeError("ISOLATED_BRIDGE_IDENTITY_MISMATCH")

    def call(self,path,data=None):
        req=Request("http://127.0.0.1:8766"+path,
            data=None if data is None else json.dumps(data,ensure_ascii=False).encode(),
            headers={"Authorization":"Bearer "+self._token,"Content-Type":"application/json"})
        with build_opener(NoRedirect).open(req,timeout=8) as res:
            return json.loads(res.read(2_000_000))

    @staticmethod
    def marker(key):
        # No user content inside the marker.
        import hashlib
        return "[MeowAI-Pilot:"+hashlib.sha256(key.encode()).hexdigest()+"] "

    def tick(self,board):
        states=board.active_live_jobs()
        uncertain=[x for x in states if x["state"]=="sending_unknown"]
        if uncertain:
            recent=self.call("/api/v1/tasks?limit=100")
            if isinstance(recent,dict):
                recent=recent.get("tasks",[])
            for j in uncertain:
                matches=[t for t in recent if t.get("assignee")=="gemini-neon" and
                         t.get("objective","").startswith(self.marker(j["id"])) and
                         re.fullmatch("[0-9a-f]{32}",t.get("task_id",""))]
                if len(matches)==1:
                    board.adopt(j["id"],matches[0]["task_id"])
        for j in states:
            if not j["upstream"] or j["state"] in {"review","accepted","failed","rejected"}:
                continue
            t=self.call("/api/v1/tasks/"+j["upstream"])
            report=t.get("report")
            board.sync(j["id"],t["status"],report.get("summary") if isinstance(report,dict) else None)
        j=board.next_live()
        if j:
            t=self.call("/api/v1/tasks",{"objective":self.marker(j["id"])+j["detail"]["objective"],
                "context":"Isolated MeowAI pilot. Only analyze the user-entered request and respond via MeowAI MCP. No commands, file changes, external communications or access to other projects.",
                "acceptance_criteria":["Provide a concise read-only result or explain the specific blocker."],
                "risk":"low","assignee":"gemini-neon","operation":"analysis"})
            if re.fullmatch("[0-9a-f]{32}",t.get("task_id","")):
                board.adopt(j["id"],t["task_id"])

def start(board,port,bridge=None):
    nonce=secrets.token_urlsafe(24)
    page=(HERE/"board.html").read_text(encoding="utf-8").replace("__NONCE__",nonce)
    stop=threading.Event()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*_):
            pass
        def reply(self,status,body,kind="application/json; charset=utf-8"):
            raw=(body if isinstance(body,str) else json.dumps(body,ensure_ascii=False)).encode()
            self.send_response(status)
            self.send_header("Content-Type",kind)
            self.send_header("Content-Length",str(len(raw)))
            self.send_header("Cache-Control","no-store")
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("X-Frame-Options","DENY")
            self.send_header("Referrer-Policy","no-referrer")
            self.send_header("Content-Security-Policy","default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(raw)
        @property
        def host(self):
            return "127.0.0.1:"+str(self.server.server_address[1])
        def do_GET(self):
            if self.headers.get("Host")!=self.host:
                self.reply(403,{"error":"HOST"});return
            if self.path=="/":
                self.reply(200,page,"text/html; charset=utf-8")
            elif self.path=="/api/state":
                self.reply(200,board.state())
            else:
                self.reply(404,{"error":"NOT_FOUND"})
        def do_POST(self):
            if (self.headers.get("Host")!=self.host or
                self.headers.get("Origin")!="http://"+self.host or
                not secrets.compare_digest(self.headers.get("X-MeowAI",""),nonce)):
                self.reply(403,{"error":"ORIGIN_OR_TOKEN"});return
            try:
                n=int(self.headers.get("Content-Length","0"))
                if self.headers.get_content_type()!="application/json" or not 0<n<=4096:
                    raise ValueError("INVALID_BODY")
                data=json.loads(self.rfile.read(n))
                if not isinstance(data,dict):
                    raise ValueError("INVALID_BODY")
                if self.path=="/api/route":
                    self.reply(200,board.route(data))
                elif self.path=="/api/jobs":
                    self.reply(200,board.enqueue(data))
                elif self.path=="/api/roles":
                    board.set_role(data["role"],data["model"],data["effort"])
                    self.reply(200,{"ok":True})
                elif self.path=="/api/quota":
                    board.set_quota(data["model"],data["remaining"],"手动录入（非厂商 API）" if board.live else "Demo fixture",data.get("reset"))
                    self.reply(200,{"ok":True})
                else:
                    self.reply(404,{"error":"NOT_FOUND"})
            except Conflict:
                self.reply(409,{"error":"IDEMPOTENCY_KEY_REUSED"})
            except (ValueError,KeyError,TypeError):
                self.reply(400,{"error":"INVALID_INPUT"})
    httpd=ThreadingHTTPServer(("127.0.0.1",port),Handler)
    def worker():
        while not stop.wait(1):
            try:
                bridge.tick(board) if bridge else board.tick_demo()
            except Exception as error:
                print("Worker paused on",type(error).__name__,flush=True)
    threading.Thread(target=worker,daemon=True).start()
    return httpd,stop

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--port",type=int,default=18860)
    p.add_argument("--live-neon",action="store_true")
    args=p.parse_args()
    mode="neon-live" if args.live_neon else "demo"
    bridge=NeonBridge() if args.live_neon else None
    db=HERE/(mode+".sqlite3")
    board=Board(db,live=bool(bridge),live_session=SESSION if bridge else None)
    app,stop=start(board,args.port,bridge)
    print(f"MeowAI {mode} http://127.0.0.1:{app.server_address[1]}/",flush=True)
    try:
        app.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        app.server_close()
if __name__=="__main__":
    main()
