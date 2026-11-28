#!/bin/bash
# Mac -> machine: the repo (code only: no adapters, zips, logs) and .env (chmod 600). Usage: cloud/push.sh <ip> <key.pem>
set -euo pipefail
IP=$1 KEY=$2
cd "$(dirname "$0")/.."
SSH="ssh -i $KEY -o StrictHostKeyChecking=accept-new"
$SSH ubuntu@$IP 'sudo mkdir -p /scratch/phalle.y && sudo chown -R ubuntu:ubuntu /scratch'
rsync -az -e "$SSH" --exclude .git --exclude '*.zip' --exclude '*.ipynb' --exclude 'submissions/*/adapters/' \
  --exclude kaggle_datasets --exclude results_cloud --exclude '__pycache__' --exclude '*.out' --exclude .env \
  ./ ubuntu@$IP:/scratch/phalle.y/gemma-dev-agent/
rsync -az -e "$SSH" --chmod=F600 .env ubuntu@$IP:/scratch/phalle.y/gemma-dev-agent/.env
echo "pushed $(git rev-parse --short HEAD)$(git diff --quiet || echo '+local changes') to $IP"
