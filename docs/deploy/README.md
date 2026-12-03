# Running SENTINEL as a systemd service

The unit file [`sentinel.service`](sentinel.service) runs the API as a managed
daemon: auto-start on boot, auto-restart on crash, logs in the journal. It is
written for the current deployment (`User=user`, `WorkingDirectory=/var/www/sentinel`,
port `8080`, local Postgres) — adjust those lines if yours differ.

## Install (on the server)

```bash
cd /var/www/sentinel
git pull origin master              # brings in docs/deploy/sentinel.service

# (recommended) switch the app out of development mode:
sed -i 's/^ENVIRONMENT=.*/ENVIRONMENT=production/' .env

# install the unit (needs sudo — it goes under /etc/systemd/system):
sudo cp docs/deploy/sentinel.service /etc/systemd/system/sentinel.service
sudo systemctl daemon-reload
sudo systemctl enable --now sentinel          # start now + on every boot
```

## Operate

```bash
systemctl status sentinel               # is it running?
journalctl -u sentinel -f               # live logs (Ctrl-C to stop watching)
journalctl -u sentinel -n 100 --no-pager
sudo systemctl restart sentinel         # after a code change / git pull
sudo systemctl stop sentinel            # stop
sudo systemctl disable sentinel         # stop auto-start on boot
```

## Verify after start

```bash
curl -s localhost:8080/api/v1/ready     # {"status":"ok","database":true,"models_loaded":true}
nvidia-smi                              # the uvicorn python process should appear using ~2-3 GB
```

## Notes

- **Single worker on purpose.** The GPU models load once per process and, with
  no Redis, rate-limit windows and the import job-store are in-process. To scale
  to multiple workers, set `REDIS_URL` first, then append `--workers N` to
  `ExecStart`.
- **Remote Postgres?** Drop the `Requires=postgresql.service` line (and the
  matching `After=`) from the unit — otherwise systemd waits for a local
  `postgresql.service` that does not exist.
- **TLS / exposure.** The unit binds `0.0.0.0:8080` directly. For public access
  put nginx (or Caddy) in front for TLS and a firewall rule, per
  [`../SECURITY_AUDIT.md`](../SECURITY_AUDIT.md) §8. Don't expose `:8080`
  unencrypted to the internet.
- **After each deploy:** `git pull` → `sudo systemctl restart sentinel`. If you
  changed Python deps, `./venv/bin/pip install -r requirements.txt` first; if a
  new migration landed, `./venv/bin/alembic upgrade head` first.
