# Running on a rented Ubuntu machine instead of the cluster

Same scripts, same paths: the machine gets a `/scratch/phalle.y/` folder, so everything under `cluster/`
works unchanged (run with `bash`, no Slurm).

From the Mac (repo root), with the machine's IP and key:

    cloud/push.sh <ip> <key.pem>            # copy the repo (+ .env) to the machine
    ssh -i <key.pem> ubuntu@<ip> 'bash /scratch/phalle.y/gemma-dev-agent/cloud/box_setup.sh'   # ~1 h
    ssh -i <key.pem> ubuntu@<ip> 'bash /scratch/phalle.y/gemma-dev-agent/cloud/run_hosted31b.sh'
    cloud/pull.sh <ip> <key.pem>            # copy results back to results_cloud/ (repeat any time)

The private GitHub repo is never cloned on the machine (no GitHub credentials there): the code is copied.
