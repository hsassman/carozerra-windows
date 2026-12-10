"""Private media remote served through Tailscale Serve."""
import json
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

PAGE = """<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="apple-mobile-web-app-capable" content="yes"><title>Carozerra Remote</title>
<style>body{background:#101416;color:#a3fff4;font:18px monospace;max-width:32rem;margin:10vh auto;padding:1rem}h2{background:#050909;padding:1rem;text-shadow:0 0 6px teal;overflow-wrap:anywhere}button,input{font:inherit;padding:.7rem;margin:.2rem;background:#273235;color:white;border:1px solid #527070;border-radius:5px}</style>
<h1>Carozerra</h1><label>Pairing key <input id="key" type="password"></label><h2 id="track">Connecting…</h2>
<fieldset id="controls" disabled><legend>PC playback</legend><button data-action="previous">Previous</button><button data-action="play_pause">Play / pause</button><button data-action="next">Next</button><p><label>Volume <input id="volume" type="range" min="0" max="100"></label></p></fieldset>
<script>
const key=document.querySelector('#key'), volume=document.querySelector('#volume');
key.value=localStorage.getItem('pair')||'';
key.onchange=()=>{localStorage.setItem('pair',key.value); refresh()};
async function request(path,method='GET'){
 const r=await fetch(path,{method,headers:{Authorization:'Bearer '+key.value},signal:AbortSignal.timeout(5000)});
 if(!r.ok) throw Error(r.status===403?'Enter the pairing key from your PC':'PC unavailable');
 return r;
}
async function refresh(){try{const s=await (await request('/state')).json();
 track.textContent=s.title||'No track reported';controls.disabled=false;
 if(document.activeElement!==volume && s.volume!==null)volume.value=s.volume;
}catch(e){track.textContent=e.message;controls.disabled=true}}
async function send(action){try{await request('/control/'+action,'POST')}catch(e){track.textContent=e.message}}
controls.onclick=e=>{if(e.target.dataset.action)send(e.target.dataset.action)};
volume.onchange=()=>{send('volume/'+volume.value);volume.blur()};
setInterval(()=>{if(!document.hidden)refresh()},2000);window.onpageshow=refresh;
</script>"""


def start(key, command):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, body=b"", kind="text/plain"):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)

        def authorized(self):
            return secrets.compare_digest(self.headers.get("Authorization", "").encode(),
                                          ("Bearer " + key).encode())

        def do_GET(self):
            if self.path == "/":
                self.reply(200, PAGE.encode(), "text/html; charset=utf-8")
            elif self.path == "/state" and self.authorized():
                self.reply(200, json.dumps(self.server.state).encode(), "application/json")
            else:
                self.reply(403)

        def do_POST(self):
            if not self.authorized():
                return self.reply(403)
            prefix = "/control/"
            action = self.path.removeprefix(prefix)
            valid = {"previous", "next", "play_pause"} | {f"volume/{n}" for n in range(101)}
            if not self.path.startswith(prefix) or action not in valid:
                return self.reply(400)
            command(action)
            self.reply(202)

    server = ThreadingHTTPServer(("127.0.0.1", 8765), Handler)
    server.state = {"title": "", "volume": None}
    Thread(target=server.serve_forever, daemon=True).start()
    return server
