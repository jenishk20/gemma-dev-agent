#!/bin/bash
# On the machine: hosted Gemma 4 31B (W&B Inference) runs our 31B agent (submissions/31b_v2_gen, T 0.7) on the
# 100 TRAINING tasks, TRIES tries in parallel, each with a hard spending cap (BUDGET dollars). Every model call is
# recorded (model_calls.jsonl.gz) for training. Runs in the background; safe to log out.
# Results: /scratch/phalle.y/gda/results/self_31b_v2_gen_<id>_try<n>/ ; logs: /scratch/phalle.y/gda/logs/
set -euo pipefail
TRIES=${TRIES:-3} BUDGET=${BUDGET:-3} C=${C:-8}
REPO=/scratch/phalle.y/gemma-dev-agent
LOGS=/scratch/phalle.y/gda/logs
ID=$(date +%m%d%H%M)
cd "$REPO"
for TRY in $(seq 1 "$TRIES"); do
  SLURM_ARRAY_JOB_ID=$ID SLURM_JOB_ID=$ID SLURM_ARRAY_TASK_ID=$TRY TEACHER=google/gemma-4-31B-it SUB=submissions/31b_v2_gen \
    TAG=self_31b_v2_gen BUDGET=$BUDGET C=$C N=0 nohup bash cluster/ood_teacher.sh > "$LOGS/hosted31b_${ID}_try$TRY.out" 2>&1 &
  sleep 20                                          # stagger the starts
done
echo "started $TRIES tries (id $ID, \$$BUDGET cap each, $C tasks at a time each). Logs: $LOGS/hosted31b_${ID}_try*.out"
