#!/bin/bash
# machine -> Mac: results folders (runs, recorded model calls, spend) into results_cloud/. Usage: cloud/pull.sh <ip> <key.pem> [pattern]
set -euo pipefail
IP=$1 KEY=$2 PAT=${3:-*}
cd "$(dirname "$0")/.."
mkdir -p results_cloud
rsync -az -e "ssh -i $KEY" --include "$PAT/" --include "$PAT/**" --exclude '*' \
  "ubuntu@$IP:/scratch/phalle.y/gda/results/" results_cloud/
du -sh results_cloud/* 2>/dev/null | tail -20
