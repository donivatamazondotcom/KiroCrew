"""Test 3 of the custom Crew spec: pre-install live test on a scratch gateway.

Starts the built app's backend as a second gateway on port 6777 with a scratch
home, signs in with the READY token (kept in memory), polls the @ picker search
with extra_roots=1 for a vault note, checks the same call without the flag does
not return it, then ends the gateway with SIGTERM to its own pid.
"""
import http.cookiejar, json, os, shutil, signal, subprocess, sys, time, urllib.parse, urllib.request

APP = sys.argv[1]
HOME = "/tmp/kc-custom-test"
PORT = 6777
PROJECT = "/Users/doniv/Documents/AutoSA"
VAULT = "/Users/doniv/Documents/donivatamazondotcom"
NOTE = "Durable agent tool model"
CLI = f"{APP}/Contents/Resources/backend-dist/kirocrew-backend/bin/kirocrew"

shutil.rmtree(HOME, ignore_errors=True)
os.makedirs(HOME, mode=0o700)
json.dump({"files": {"picker_extra_roots": {PROJECT: [VAULT]}}}, open(f"{HOME}/config.json", "w"))
env = dict(os.environ, KIROCREW_HOME=HOME, KIROCREW_SKIP_MODEL_DOWNLOAD="1")
env.pop("KIROCREW_PORT", None)
log = open(f"{HOME}/gateway.log", "w")
proc = subprocess.Popen([CLI, "gateway", "--test-mode", "--port", str(PORT)], env=env,
                        stdout=subprocess.PIPE, stderr=log, text=True, start_new_session=True)
ready = None
t0 = time.time()
while time.time() - t0 < 180:
    line = proc.stdout.readline()
    if not line:
        if proc.poll() is not None:
            break
        continue
    if line.startswith("KIROCREW_READY:"):
        ready = json.loads(line[len("KIROCREW_READY:"):])
        break
if not ready:
    print("FAIL: no READY line; see", f"{HOME}/gateway.log"); proc.kill(); sys.exit(1)
token = ready.get("token") or ready.get("dashboard_token")
gw_pid = ready.get("pid") or proc.pid
print("gateway ready on", PORT, "pid", gw_pid, "keys", sorted(k for k in ready if "token" not in k))

jar = http.cookiejar.CookieJar()
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
op.open(f"http://127.0.0.1:{PORT}/?token={urllib.parse.quote(token)}", timeout=30).read()
token = None

def search(extra):
    q = {"q": NOTE.lower()[:12], "project": PROJECT, "limit": "30"}
    if extra:
        q["extra_roots"] = "1"
    r = op.open(f"http://127.0.0.1:{PORT}/api/file-search?" + urllib.parse.urlencode(q), timeout=30)
    return json.loads(r.read())

def hit(res):
    blob = json.dumps(res)
    return (NOTE + ".md") in blob

ok = False
res = None
for i in range(30):
    res = search(True)
    if hit(res):
        ok = True
        break
    time.sleep(2)
print("with extra_roots=1:", "FOUND" if ok else "NOT FOUND", f"after {i + 1} tries")
if ok:
    for item in (res.get("results") or res.get("files") or [])[:5]:
        print("  ", {k: item.get(k) for k in ("path", "name", "root", "kind") if isinstance(item, dict)})
res2 = search(False)
print("without flag:", "FOUND (bad)" if hit(res2) else "not found (good)")

os.kill(int(gw_pid), signal.SIGTERM)
try:
    proc.wait(timeout=30)
except subprocess.TimeoutExpired:
    os.killpg(proc.pid, signal.SIGKILL)
time.sleep(1)
free = subprocess.run(["lsof", "-nP", "-t", f"-iTCP:{PORT}", "-sTCP:LISTEN"], capture_output=True, text=True).stdout.strip()
print("port 6777 free:", not free)
left = subprocess.run(["pgrep", "-f", HOME], capture_output=True, text=True).stdout.split()
print("descendants left (Test 7):", left)
sys.exit(0 if ok and not hit(res2) else 1)
