#!/usr/bin/env python3
"""Blender frame worker for SaladCloud (runs inside the container; stdlib only).

Holds NO credentials. Everything comes from one job file at $JOB_URL (public-read S3 object under an
unguessable prefix), written by cloud_salad.sh on the Mac:
  {
    "bundle_url": "...", "bundle_sha256": "...",      # tar.gz of the scene, extracted at "root"
    "root": "<the scene folder's path on the Mac>",  # mirrored so the shared scripts run unchanged
    "links": {"<link>": "<target>"},
    "cwd": "...", "env": {...}, "argv": [... "{FRAMELIST}" ... "{OUT}" ...],
    "frames": [2, 50, ...], "out_pattern": "f_{:04d}.png",
    "done_regex": "ROOM rendered (\\S+) frame (\\d+)",  # a log line that means "this frame's file is complete"
    "outputs": {"2": {"get": "https://...", "put": "https://...presigned..."}, ...},
    "reports": [{"get": ..., "put": ...}, ...],       # a few slots for this attempt's log + timings (first free one)
    "max_min": 60
  }
Per frame: skip if its output already exists (HEAD on the public URL), else render, then PUT the PNG as soon as
Blender logs it as done. So an interrupted / reallocated replica that starts again only renders what is missing
(frames are idempotent). Exits 0 when every frame is present, non-zero on failure; the container group uses
restart_policy "never", so the replica stops and billing stops. A hard limit (max_min, also $MAX_MIN) kills Blender
and exits even if something hangs.
"""
import hashlib, json, os, queue, random, re, subprocess, sys, tarfile, threading, time, urllib.request, urllib.error

T0 = time.time()


def _ssl_context():
    """Blender's bundled Python does not find the system CA store by itself (its OpenSSL looks in the build machine's
    path), so every HTTPS call failed with CERTIFICATE_VERIFY_FAILED and the worker exited 1 (Salad pilot 2026-12-11)."""
    import ssl
    for cafile in (os.environ.get("SSL_CERT_FILE"), "/etc/ssl/certs/ca-certificates.crt"):
        if cafile and os.path.exists(cafile):
            return ssl.create_default_context(cafile=cafile)
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=_ssl_context()))
LOG_LINES = []
TIMES = {"container_start": T0}
_lock = threading.Lock()


def log(*a):
    s = "[%7.1f] %s" % (time.time() - T0, " ".join(str(x) for x in a))
    print(s, flush=True)
    with _lock:
        LOG_LINES.append(s)


def http(method, url, data=None, headers=None, timeout=120):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with OPENER.open(req, timeout=timeout) as r:
            return r.status, r.read() if method != "HEAD" else b""
    except urllib.error.HTTPError as e:
        return e.code, b""
    except (urllib.error.URLError, OSError) as e:      # DNS, TLS, timeouts: report, never crash
        log("network error on", method, url.split("?")[0][-60:], type(e).__name__, str(e)[:200])
        return 0, b""


def retry(fn, tries=4, wait=5):
    for i in range(tries):
        try:
            r = fn()
            if r:
                return r
        except Exception as e:
            log("retryable error:", type(e).__name__, str(e)[:200])
        time.sleep(wait * (i + 1))
    return None


def exists(url):
    return http("HEAD", url, timeout=30)[0] == 200


def put_file(url, path, ctype="image/png"):
    data = open(path, "rb").read()
    return retry(lambda: http("PUT", url, data, {"Content-Type": ctype}, timeout=300)[0] == 200)


def main():
    job_url = os.environ.get("JOB_URL")
    if not job_url:
        log("no JOB_URL"); return 2
    log("worker start; machine", os.environ.get("SALAD_MACHINE_ID", "?"), "group", os.environ.get("SALAD_CONTAINER_GROUP_ID", "?"))
    code, raw = http("GET", job_url)
    if code != 200:
        log("job file HTTP", code); return 3
    job = json.loads(raw)
    max_min = float(os.environ.get("MAX_MIN") or job.get("max_min") or 60)
    # Salad restarts a replica after ANY exit (restart_policy "never" is not honoured), which resets a per-container timer.
    # deadline_epoch is absolute (set by the launcher): after it, no restart renders anything.
    dl = job.get("deadline_epoch")
    if dl:
        left = (float(dl) - time.time()) / 60
        if left <= 0:
            log("job deadline passed - nothing rendered"); report(job, "deadline"); return 0
        max_min = min(max_min, left)

    # hard time limit, independent of anything below
    def _deadline():
        time.sleep(max_min * 60)
        log("HARD LIMIT: %s min reached - killing Blender and exiting" % max_min)
        report(job, "hard_limit")
        os._exit(124)
    threading.Thread(target=_deadline, daemon=True).start()

    try:
        gpu = subprocess.run(["nvidia-smi", "--query-gpu=name,driver_version,memory.total", "--format=csv,noheader"],
                             capture_output=True, text=True, timeout=30).stdout.strip()
    except Exception as e:
        gpu = "nvidia-smi failed: %s" % e
    log("GPU:", gpu); TIMES["gpu"] = gpu

    outs = {int(k): v for k, v in job["outputs"].items()}
    missing = [f for f in job["frames"] if not exists(outs[f]["get"])]
    log("frames:", len(job["frames"]), "missing:", len(missing))
    if not missing:
        report(job, "nothing_to_do"); return 0
    if os.environ.get("SALAD_REPLICA_SHUFFLE", "1") == "1" and int(os.environ.get("REPLICAS", "1")) > 1:
        random.shuffle(missing)   # several replicas: start in different places so they overlap less

    # scene bundle (checksum-verified), extracted at the Mac's absolute path
    t = time.time()
    code, raw = retry(lambda: (lambda r: r if r[0] == 200 else None)(http("GET", job["bundle_url"], timeout=600))) or (0, b"")
    if hashlib.sha256(raw).hexdigest() != job["bundle_sha256"]:
        log("bundle checksum mismatch / download failed (HTTP %s, %d bytes)" % (code, len(raw))); report(job, "bundle_failed"); return 4
    os.makedirs(job["root"], exist_ok=True)
    tmp = "/tmp/bundle.tgz"; open(tmp, "wb").write(raw)
    with tarfile.open(tmp) as tf:
        tf.extractall(job["root"], filter="data")
    for link, target in (job.get("links") or {}).items():
        if not os.path.lexists(link):
            os.symlink(target, link)
    TIMES["bundle_s"] = round(time.time() - t, 1); TIMES["bundle_bytes"] = len(raw)
    log("bundle %.1f MB in %.1f s" % (len(raw) / 1e6, TIMES["bundle_s"]))

    # GPU backend: OptiX (as on RunPod). Salad nodes are Windows PCs running the container under WSL2, where the driver's
    # Linux libraries come from /usr/lib/wsl/lib and OptiX ships as libnvoptix_loader.so.1, not libnvoptix.so.1 (what Blender
    # dlopens): link it under that name. If OptiX still is not there, use CUDA only when the job allows it; never the CPU.
    t = time.time()
    env_gpu = dict(os.environ)
    found = sorted(set(subprocess.run("ls -1 /usr/lib/wsl/lib /usr/lib/wsl/drivers/*/ /usr/lib/x86_64-linux-gnu 2>/dev/null | grep -i -E 'optix|nvoptix'",
                                      shell=True, capture_output=True, text=True).stdout.split()))
    log("optix libraries on this node:", found or "none"); TIMES["optix_libs"] = found
    def probe(backend, env):
        r = subprocess.run(["/opt/blender/blender", "-b", "--factory-startup", "--python-expr",
                            "import bpy; p=bpy.context.preferences.addons['cycles'].preferences; p.compute_device_type='%s'; p.get_devices(); "
                            "print('DEVICES', [(d.name, d.type) for d in p.devices])" % backend], capture_output=True, text=True, timeout=300, env=env)
        d = [l for l in r.stdout.splitlines() if l.startswith("DEVICES")]
        log(backend, d[0] if d else "no DEVICES line: " + (r.stderr or r.stdout)[-300:])
        return bool(d) and ("'%s'" % backend) in d[0]
    backend = None
    if probe("OPTIX", env_gpu):
        backend = "OPTIX"
    else:
        loader = next((p for p in ("/usr/lib/wsl/lib/libnvoptix_loader.so.1", "/usr/lib/wsl/lib/libnvoptix.so.1") if os.path.exists(p)), None)
        if loader:
            os.makedirs("/opt/optix-shim", exist_ok=True)
            if not os.path.lexists("/opt/optix-shim/libnvoptix.so.1"):
                os.symlink(loader, "/opt/optix-shim/libnvoptix.so.1")
            env_gpu["LD_LIBRARY_PATH"] = "/opt/optix-shim:/usr/lib/wsl/lib:" + env_gpu.get("LD_LIBRARY_PATH", "")
            if probe("OPTIX", env_gpu):
                backend = "OPTIX"; log("OptiX via the WSL shim", loader)
        if backend is None and job.get("allow_cuda_fallback") and probe("CUDA", env_gpu):
            backend = "CUDA"; log("OptiX unavailable - CUDA fallback (allowed by the job)")
    TIMES["probe_s"] = round(time.time() - t, 1); TIMES["backend"] = backend
    if backend is None:
        log("no OPTIX device (and no allowed CUDA fallback) - stopping (nothing rendered on CPU)"); report(job, "no_optix"); return 5

    out_dir = "/root/out"; os.makedirs(out_dir, exist_ok=True)
    pattern = os.path.join(out_dir, re.sub(r"\{[^}]*\}", "####", job["out_pattern"]))
    sub = {"{FRAMELIST}": ",".join(str(f) for f in missing), "{OUT}": pattern}
    argv = [sub.get(a, a) for a in job["argv"]]
    env = dict(env_gpu); env.update({k: sub.get(v, v) for k, v in job["env"].items()})
    if env.get("CYCLES_BACKEND") and backend != env["CYCLES_BACKEND"]:
        log("backend", env["CYCLES_BACKEND"], "->", backend); env["CYCLES_BACKEND"] = backend
    env["FRAMELIST"] = sub["{FRAMELIST}"]
    done_re = re.compile(job["done_regex"])
    uploads, frame_times = [], {}
    q = queue.Queue()
    def uploader():
        while True:
            item = q.get()
            if item is None:
                return
            p, f = item
            uploads.append((f, bool(put_file(outs[f]["put"], p))))
            log("uploaded frame", f, "ok" if uploads[-1][1] else "FAILED")
    up = threading.Thread(target=uploader, daemon=True); up.start()
    TIMES["blender_start"] = time.time()
    log("blender:", " ".join(a if len(a) < 120 else a[:117] + "..." for a in argv))
    proc = subprocess.Popen(argv, cwd=job["cwd"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    last = time.time()
    for line in proc.stdout:
        line = line.rstrip()
        if re.search(r"Error|Traceback|PHASE|WALKIN|ROOM rendered|POD_RUN", line):
            log("BL", line[:300])
        m = done_re.search(line)
        if m and int(m.group(2)) in outs:
            frame_times[int(m.group(2))] = round(time.time() - last, 1); last = time.time()
            q.put((m.group(1), int(m.group(2))))
    proc.wait()
    q.put(None); up.join()
    TIMES["blender_s"] = round(time.time() - TIMES["blender_start"], 1); TIMES["blender_rc"] = proc.returncode
    TIMES["frame_s"] = frame_times
    failed = [f for f, ok in uploads if not ok]
    still = [f for f in job["frames"] if not exists(outs[f]["get"])]
    log("blender rc", proc.returncode, "uploaded", len(uploads) - len(failed), "upload failures", failed, "still missing", still)
    report(job, "done" if not still else "incomplete")
    return 0 if not still else 6



def report(job, status):
    """Log + timings into the first free report slot (each attempt / replacement instance gets its own)."""
    TIMES["status"] = status; TIMES["total_s"] = round(time.time() - T0, 1)
    body = json.dumps({"times": TIMES, "log": LOG_LINES[-400:],
                       "machine": os.environ.get("SALAD_MACHINE_ID"), "instance": os.environ.get("HOSTNAME")}, indent=1).encode()
    for slot in job.get("reports", []):
        if not exists(slot["get"]):
            if retry(lambda: http("PUT", slot["put"], body, {"Content-Type": "application/json"})[0] == 200, tries=3):
                return
    log("no free report slot")


if __name__ == "__main__":
    rc = 1
    try:
        rc = main()
    except Exception as e:
        log("FATAL", type(e).__name__, str(e)[:500])
    log("exit", rc)
    sys.stdout.flush()
    os._exit(rc)
