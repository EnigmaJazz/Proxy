# Proxy

## What this is

An OpenAI-compatible front for one PolyStrata large-model server
(`127.0.0.1:18600`, model `qwen4-35b-a3b-ud-iq4_xs`). Intent classification is
deterministic and local: word-boundary rules on the cleaned latest user turn
select the task type, with fast paths for Dream v2, compaction and scheduled
cron prompts. Only request parameters vary by task type. The proxy never
starts, stops or swaps a model service.

## Development

```bash
.venv/bin/python proxy.py
.venv/bin/python -m pytest tests/ -q -p no:cacheprovider
```

## Deployment

These fish commands run in the live checkout at `/mnt/ai_storage/kinver-hub/proxy`.
Do not run them from this worktree.

Switch-over:

```fish
sudo systemctl stop ai-proxy
pkill -TERM -u james -f 'serve/server.py --engine strata'
cd /mnt/ai_storage/kinver-hub/proxy
git switch --detach feat/polystrata-proxy
sed -e 's|__PROXY_USER__|james|g' -e 's|__POLYSTRATA_ROOT__|/mnt/ai_storage/polystrata|g' polystrata.service | sudo tee /etc/systemd/system/polystrata.service
sudo systemctl daemon-reload
sudo systemctl enable --now polystrata
curl -sf http://127.0.0.1:18600/health; and sudo systemctl start ai-proxy
curl -s http://127.0.0.1:13000/health
```

Rollback:

```fish
sudo systemctl stop ai-proxy
sudo systemctl disable --now polystrata
cd /mnt/ai_storage/kinver-hub/proxy
git switch main
sudo systemctl reset-failed llama-professional
sudo systemctl start llama-professional
sudo systemctl start ai-proxy
```

Warning: `llama-professional` cannot start. The known cause is a broken model
link: `/home/james/kinver-hub/models/Professional.gguf` points to
`Nail-Qwen3.6-35B-A3B-MTP-UD-IQ4_XS.gguf`, and that target file does not exist.
The owner must restore that file or point the link to a different model before
`llama-professional` can start. Running `git switch main` alone does not give a
large model.
