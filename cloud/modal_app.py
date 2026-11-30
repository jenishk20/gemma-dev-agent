"""Run the cluster scripts on Modal (no cluster needed). Same paths as the cluster, so cluster/*.sh run unchanged.

  image   Kaggle's exact package set (wheelhouse + cluster/requirements-lock.txt) in /opt/venv, built once
  volume  "gda" at /scratch/phalle.y/gda: competition data, models, test libraries, results, adapters, logs
  code    this repo, mounted fresh at /scratch/phalle.y/gemma-dev-agent on every run (never .env)
  secret  "gda-keys": KAGGLE_API_KEY, WANDB_API_KEY, WANDB_ENTITY

    M=~/Northeastern/Projects/valshack-tinker-cp/.venv/bin/modal
    $M run cloud/modal_app.py::setup                                   # data + test libraries + weights (CPU)
    $M run cloud/modal_app.py::job --kind cpu --name x --cmd 'bash cluster/ood_teacher.sh'
    $M run cloud/modal_app.py::job --kind l40s --name y --cmd 'SUB=submissions/e4b_baseline N=2 bash cluster/eval.sbatch'
    $M volume get gda logs/<name>.out -                                 # read a job's log

Jobs are spawned and keep running on Modal after this Mac disconnects (use `modal run --detach`).
Every job writes start/end rows to logs/ledger.jsonl on the volume; `status` prints them and the total, and a job
is refused if total + its cap would pass BUDGET_USD. Each job's cap is enforced by Modal's timeout.
"""
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import modal

BUDGET_USD = 80.0
GDA = "/scratch/phalle.y/gda"
REPO = "/scratch/phalle.y/gemma-dev-agent"
LOCAL = Path(__file__).resolve().parent.parent

# Modal list prices (modal.com/pricing, 2026-11-29), USD per hour; CPU per physical core, memory per GiB
GPU_HOUR = {None: 0.0, "L4": 0.7992, "L40S": 1.9512, "A100-80GB": 2.4984, "H100": 3.9492, "H200": 4.5396}
CORE_HOUR, GIB_HOUR = 0.04716, 0.007992
KINDS = {  # kind: (gpu, physical cores, memory GiB)
    "cpu": (None, 8, 48),
    "l4": ("L4", 8, 32),
    "l40s": ("L40S", 8, 32),
    "h100": ("H100", 8, 64),
    "h200": ("H200", 8, 128),
}


def usd_per_hour(kind):
    gpu, cores, mem = KINDS[kind]
    return GPU_HOUR[gpu] + cores * CORE_HOUR + mem * GIB_HOUR


# GPU functions only with GDA_GPU=1 (Modal refuses to deploy any GPU function until the account has a payment
# method). Baked into the image env so the container defines the same functions as the deploy.
GPU_ON = os.environ.get("GDA_GPU", "0")
app = modal.App("gda")
vol = modal.Volume.from_name("gda", create_if_missing=True, version=2)
secret = modal.Secret.from_name("gda-keys")

WHEELS = "/opt/wheelhouse"
image = (
    modal.Image.from_registry("ubuntu:24.04", add_python="3.12")
    .apt_install("unzip", "git", "build-essential", "curl", "rsync", "ca-certificates", "util-linux")
    .pip_install("uv", "kaggle>=2.0", "six")
    .add_local_file(LOCAL / "cluster/requirements-lock.txt", "/opt/build/requirements-lock.txt", copy=True)
    .add_local_file(LOCAL / "cluster/overrides.txt", "/opt/build/overrides.txt", copy=True)
    .run_commands(
        # Kaggle's wheelhouse (same versions as the scorer); Kaggle strips '+' from names ("cu128" -> "+cu128")
        "bash -c 'export KAGGLE_API_TOKEN=$KAGGLE_API_KEY && kaggle datasets download "
        f"metric/gemma-4-developer-agent-wheelhouse -p {WHEELS} --unzip -q'",
        f"bash -c 'cd {WHEELS} && for w in *.whl; do case $w in *cutlass*) rm -f $w; continue;; esac; "
        "if [[ $w == *cu128* && $w != *+* ]]; then mv $w ${w/cu128/+cu128}; fi; done; ls | wc -l'",
        "bash -c 'uv venv /opt/venv --python $(command -v python3.12 || command -v python3)'",
        f"uv pip install --python /opt/venv/bin/python --find-links {WHEELS} --override /opt/build/overrides.txt "
        "-r /opt/build/requirements-lock.txt",
        "uv pip install --python /opt/venv/bin/python kaggle six",
        "bash -c 'mkdir -p /opt/bootstrap/bin && ln -sf $(command -v uv) /opt/bootstrap/bin/uv'",
        "/opt/venv/bin/python -c 'import vllm, torch, swegemma, adk_submission; print(vllm.__version__, torch.__version__)'",
        secrets=[secret],
    )
    .env({"GDA_ROOT": GDA, "GDA_REPO": REPO, "PYTHONUNBUFFERED": "1", "GDA_GPU": GPU_ON})
    .add_local_dir(LOCAL, REPO, ignore=[".git", ".git/**", ".env", ".env.*", "**/*.zip", "**/*.ipynb", "kaggle_datasets/**",
                                        "results_cloud/**", "submissions/*/adapters/**", "**/__pycache__/**", "*.out", ".venv/**"])
)


def _prepare():
    """Volume layout the cluster scripts expect; the venv and uv live in the image."""
    os.makedirs(f"{GDA}/logs", exist_ok=True)
    for link, target in ((f"{GDA}/venv", "/opt/venv"), (f"{GDA}/bootstrap", "/opt/bootstrap")):
        if not os.path.islink(link):
            if os.path.exists(link):
                os.rename(link, f"{link}.old_{int(time.time())}")
            os.symlink(target, link)
    key = os.environ.get("WANDB_API_KEY", "").strip()
    if key:                                               # the teacher job reads the key from this file
        with open(f"{GDA}/.wandb_key", "w") as f:
            f.write(key)
        os.chmod(f"{GDA}/.wandb_key", 0o600)
    Path(f"{GDA}/.gitlock").touch()
    os.environ["KAGGLE_API_TOKEN"] = os.environ.get("KAGGLE_API_KEY", "")


def _run(name, kind, cmd):
    _prepare()
    if os.path.exists(f"{GDA}/logs/ledger/{name}.start.json"):
        # Modal restarted this container (preemption / crash): never start the job over in the same results
        # folder (a restarted try mixed several partial attempts into one folder). Record and stop.
        msg = f"===== {name}: container restarted by Modal; not running the job again (start it fresh if needed)\n"
        print(msg, flush=True)
        with open(f"{GDA}/logs/{name}.out", "a") as f:
            f.write(msg)
        vol.commit()
        return {"event": "end", "name": name, "kind": kind, "seconds": 0, "usd": 0.0, "rc": "restarted-skipped",
                "end": time.strftime("%Y-%m-%d %H:%M:%S")}
    log = f"{GDA}/logs/{name}.out"
    stop = threading.Event()

    def committer():                                      # results become visible to other containers / `volume get`
        while not stop.wait(120):
            try:
                vol.commit()
            except Exception as e:
                print(f"[modal] commit failed: {e}", flush=True)
    threading.Thread(target=committer, daemon=True).start()
    t0 = time.time()
    os.makedirs(f"{GDA}/logs/ledger", exist_ok=True)       # one file per job+event: parallel containers writing one
    with open(f"{GDA}/logs/ledger/{name}.start.json", "w") as f:   # shared file overwrite each other's lines
        json.dump({"event": "start", "name": name, "kind": kind, "t": t0,
                   "cap_usd": float(os.environ.get("GDA_CAP_USD", "0") or 0)}, f)
    vol.commit()
    env = {**os.environ, "SLURM_JOB_ID": name, "SLURM_ARRAY_JOB_ID": os.environ.get("SLURM_ARRAY_JOB_ID", name)}
    with open(log, "a") as f:
        f.write(f"===== {name} ({kind}) start {time.strftime('%Y-%m-%d %H:%M:%S')} : {cmd}\n")
        f.flush()
        p = subprocess.Popen(["bash", "-c", cmd], cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for line in p.stdout:
            print(line, end="", flush=True)
            f.write(line)
            f.flush()
        rc = p.wait()
    secs = time.time() - t0
    row = {"event": "end", "name": name, "kind": kind, "seconds": round(secs), "usd": round(secs / 3600 * usd_per_hour(kind), 3), "rc": rc,
           "end": time.strftime("%Y-%m-%d %H:%M:%S")}
    with open(log, "a") as f:
        f.write(f"===== {name} exit {rc} after {secs / 60:.1f} min, ~${row['usd']:.2f}\n")
    with open(f"{GDA}/logs/ledger/{name}.end.json", "w") as f:
        json.dump(row, f)
    stop.set()
    vol.commit()
    return row


COMMON = dict(image=image, volumes={GDA: vol}, secrets=[secret], timeout=8 * 3600)


@app.function(cpu=KINDS["cpu"][1], memory=KINDS["cpu"][2] * 1024, **COMMON)
def run_cpu(name, cmd, env=None):
    os.environ.update(env or {})
    return _run(name, "cpu", cmd)


if GPU_ON == "1":
    @app.function(gpu="L4", cpu=KINDS["l4"][1], memory=KINDS["l4"][2] * 1024, **COMMON)
    def run_l4(name, cmd, env=None):
        os.environ.update(env or {})
        return _run(name, "l4", cmd)


    @app.function(gpu="L40S", cpu=KINDS["l40s"][1], memory=KINDS["l40s"][2] * 1024, **COMMON)
    def run_l40s(name, cmd, env=None):
        os.environ.update(env or {})
        return _run(name, "l40s", cmd)


    @app.function(gpu="H100", cpu=KINDS["h100"][1], memory=KINDS["h100"][2] * 1024, **COMMON)
    def run_h100(name, cmd, env=None):
        os.environ.update(env or {})
        return _run(name, "h100", cmd)


    @app.function(gpu="H200", cpu=KINDS["h200"][1], memory=KINDS["h200"][2] * 1024, **COMMON)
    def run_h200(name, cmd, env=None):
        os.environ.update(env or {})
        return _run(name, "h200", cmd)


RUNNERS = {"cpu": run_cpu}
if GPU_ON == "1":
    RUNNERS.update({"l4": run_l4, "l40s": run_l40s, "h100": run_h100, "h200": run_h200})

SETUP = r"""
set -euo pipefail
export PATH=$GDA_ROOT/bootstrap/bin:$PATH UV_CACHE_DIR=$GDA_ROOT/cache/uv KAGGLE_API_TOKEN=$KAGGLE_API_KEY
PY=$GDA_ROOT/venv/bin/python
echo "setup: $(nproc) CPUs, $(df -h $GDA_ROOT | awk 'NR==2{print $4}') free on the volume"
mkdir -p $GDA_ROOT/data $GDA_ROOT/models $GDA_ROOT/results $GDA_ROOT/cache
if [ ! -f $GDA_ROOT/data/tasks.jsonl ]; then
  echo "== competition data (22 GB): download + unzip on local disk, then copy to the volume"
  mkdir -p /tmp/comp && kaggle competitions download -c gemma-4-developer-agent -p /tmp/comp -q
  (cd /tmp/comp && unzip -q gemma-4-developer-agent.zip && rm gemma-4-developer-agent.zip)
  rsync -a /tmp/comp/ $GDA_ROOT/data/ && rm -rf /tmp/comp
fi
echo "== test libraries"
[ -f $GDA_ROOT/testdeps/.done ] || $PY tools/build_testdeps.py
for m in $MODELS; do
  [ -f $GDA_ROOT/models/$m/.done ] && { echo "== $m already there"; continue; }
  echo "== weights $m"
  rm -rf $GDA_ROOT/models/$m /tmp/m_$m
  kaggle models instances versions download "google/gemma-4/other/$m/2" -p /tmp/m_$m --untar -q
  rm -f /tmp/m_$m/*.tar.gz                                  # the archive --untar leaves behind
  rsync -a /tmp/m_$m/ $GDA_ROOT/models/$m/ && rm -rf /tmp/m_$m
  ls -la $GDA_ROOT/models/$m && date > $GDA_ROOT/models/$m/.done
done
echo "== checks"
$PY -c "import vllm, torch, swegemma, adk_submission; print('vllm', vllm.__version__, '| torch', torch.__version__, '| swegemma ok')"
$PY -c "n=sum(1 for _ in open('$GDA_ROOT/data/tasks.jsonl')); print(n, 'tasks')"
echo "snapshots: $(ls $GDA_ROOT/data/snapshots | wc -l)"
du -sh $GDA_ROOT/data $GDA_ROOT/models/* $GDA_ROOT/testdeps 2>/dev/null || true
echo SETUP DONE
"""


def _ledger():
    rows = []
    try:
        rows += [json.loads(l) for l in b"".join(vol.read_file("logs/ledger.jsonl")).decode().splitlines() if l.strip()]
    except Exception:
        pass
    try:
        for e in vol.listdir("logs/ledger"):
            try:
                rows.append(json.loads(b"".join(vol.read_file(e.path)).decode()))
            except Exception:
                pass
    except Exception:
        pass
    return rows


def _spent(rows=None):
    """Finished jobs at their cost; started-but-unfinished jobs (running, or killed at their cap) at
    min(cap, time so far), i.e. never under-counted."""
    rows = _ledger() if rows is None else rows
    ended = {r["name"]: r for r in rows if r.get("event", "end") == "end"}
    total = sum(r["usd"] for r in ended.values())
    for r in rows:
        if r.get("event") == "start" and r["name"] not in ended:
            so_far = (time.time() - r["t"]) / 3600 * usd_per_hour(r["kind"])
            total += min(r["cap_usd"], so_far) if r["cap_usd"] else so_far
    return total


def _spawn(kind, name, cmd, env, max_usd):
    if kind not in RUNNERS:
        raise SystemExit(f"{kind}: GPU jobs need GDA_GPU=1 (and a payment method on the Modal account)")
    spent = _spent()
    if spent + max_usd > BUDGET_USD:
        raise SystemExit(f"budget: ~${spent:.2f} spent + up to ${max_usd:.2f} for this job > ${BUDGET_USD:.0f}")
    timeout = int(min(8 * 3600, max_usd / usd_per_hour(kind) * 3600))
    full = f"{name}_{time.strftime('%m%d%H%M%S')}"
    call = RUNNERS[kind].with_options(timeout=timeout).spawn(full, cmd, {**env, "GDA_CAP_USD": str(max_usd)})
    print(f"[modal] started {full} on {kind} (~${usd_per_hour(kind):.2f}/h, cap ${max_usd:.2f} = {timeout / 3600:.1f} h); "
          f"spent so far ~${spent:.2f} of ${BUDGET_USD:.0f}\n  log: modal volume get gda logs/{full}.out -   (call {call.object_id})")


@app.local_entrypoint()
def setup(models: str = "gemma-4-e4b-it-qat-w4a16-ct gemma-4-31b-it-qat-w4a16-ct", max_usd: float = 5.0):
    _spawn("cpu", "setup", SETUP, {"MODELS": models}, max_usd)


@app.local_entrypoint()
def job(kind: str, name: str, cmd: str, env: str = "", max_usd: float = 10.0):
    """Start one job and return (it keeps running on Modal: run with --detach). env: 'K=V K2=V2'.
    max_usd is a hard cap: Modal kills the container once its run time would cost more; the job is refused
    if spent-so-far + max_usd would pass BUDGET_USD."""
    _spawn(kind, name, cmd, dict(kv.split("=", 1) for kv in env.split()) if env else {}, max_usd)


@app.local_entrypoint()
def status():
    rows = _ledger()
    ended = {r["name"] for r in rows if r.get("event", "end") == "end"}
    for r in rows:
        if r.get("event", "end") == "end":
            print(f"  done     {r['name']:40s} {r['kind']:5s} {r['seconds'] / 60:6.1f} min  ${r['usd']:.2f}  exit {r['rc']}")
        elif r["name"] not in ended:
            print(f"  running  {r['name']:40s} {r['kind']:5s} {(time.time() - r['t']) / 60:6.1f} min  (cap ${r['cap_usd']:.2f})")
    print(f"spent ~${_spent(rows):.2f} of ${BUDGET_USD:.0f}")
