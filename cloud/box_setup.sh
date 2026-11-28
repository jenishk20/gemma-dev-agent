#!/bin/bash
# On the machine: one-time setup (the cluster's setup.sh, unchanged), ~1 h, mostly downloads.
#   MODELS=" "                              CPU box for hosted runs: no weights (default)
#   MODELS="gemma-4-e4b-it-qat-w4a16-ct"    GPU box
# Log: /scratch/phalle.y/gda/logs/setup.out
set -euo pipefail
REPO=/scratch/phalle.y/gemma-dev-agent
GDA=/scratch/phalle.y/gda
mkdir -p "$GDA/logs"
exec > >(tee -a "$GDA/logs/setup.out") 2>&1
echo "box setup on $(hostname) | $(nproc) CPUs | $(free -g | awk '/Mem/{print $2}') GB RAM | $(df -h /scratch | awk 'NR==2{print $4}') free | $(date)"
command -v nvidia-smi >/dev/null && nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader || echo "no GPU (fine for hosted runs)"
sudo apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv python3-pip unzip git tmux rsync build-essential >/dev/null
[ -f "$REPO/.env" ] || { echo "missing $REPO/.env (run cloud/push.sh from the Mac)"; exit 1; }
# W&B key file the teacher job reads (key only, never printed)
grep '^WANDB_API_KEY=' "$REPO/.env" | cut -d= -f2- | tr -d "\"' \r" > "$GDA/.wandb_key"; chmod 600 "$GDA/.wandb_key"
touch "$GDA/.gitlock"
cd "$REPO"
# scripts print `git rev-parse HEAD`; a local snapshot commit (code only: .gitignore keeps .env out), no remote
[ -d .git ] || { git init -q && git add -A && git -c user.name=box -c user.email=box@localhost commit -qm "snapshot from Mac"; }
MODELS="${MODELS:- }" GDA_REPO=$REPO bash cluster/setup.sh
echo "BOX SETUP DONE $(date)"
