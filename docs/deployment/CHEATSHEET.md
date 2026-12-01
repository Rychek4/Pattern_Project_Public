# Pattern Project — Daily Command Cheat Sheet

For a server set up with [`VPS_SETUP_GUIDE.md`](VPS_SETUP_GUIDE.md). Commands assume a root shell;
prefix with `sudo` otherwise.

Server: `root@<your-server>`
Installed copy: `/opt/pattern` (runs as the `pattern` user)
Source checkout: `/root/pattern-source` (where updates are pulled)

---

## Git

`/opt/pattern` is a copy made by the setup script, not a git checkout. Git commands run in
the source checkout.

```bash
cd /root/pattern-source

# Pull the latest code
git pull

# Check status / recent history
git status
git log --oneline -10

# See what changed locally
git diff
```

To put pulled code into service, see "Update to new code" under Common Workflows.

---

## Accounts

```bash
cd /opt/pattern

# Who exists, and who has a password
sudo -u pattern venv/bin/python scripts/manage_users.py list

# Add a person, then give them a password
sudo -u pattern venv/bin/python scripts/manage_users.py add jordan "Jordan"
sudo -u pattern venv/bin/python scripts/manage_users.py set-password jordan

# Stop or allow a user's messages triggering tools
sudo -u pattern venv/bin/python scripts/manage_users.py disable-tools jordan
sudo -u pattern venv/bin/python scripts/manage_users.py enable-tools jordan
```

The first account created is the admin unless `ADMIN_USERNAME` is set in `.env`.

---

## Pattern Service (systemd)

```bash
# Start / stop / restart
systemctl start pattern
systemctl stop pattern
systemctl restart pattern

# Check if running
systemctl status pattern

# Enable on boot / disable
systemctl enable pattern
systemctl disable pattern
```

---

## Logs (journalctl)

```bash
# Follow live logs
journalctl -u pattern -f

# Last 200 lines
journalctl -u pattern -n 200

# Last 200 lines, no pager (straight to terminal)
journalctl -u pattern -n 200 --no-pager

# Logs since last boot
journalctl -u pattern -b

# Logs from today only
journalctl -u pattern --since today

# Logs from last hour
journalctl -u pattern --since "1 hour ago"

# Search logs for a keyword
journalctl -u pattern | grep "error"
```

---

## Server Power

```bash
# Reboot the server
reboot

# Shut down immediately
shutdown now

# Shut down in 10 minutes
shutdown +10

# Cancel a pending shutdown
shutdown -c
```

---

## Python / Virtualenv

```bash
cd /opt/pattern

# Activate the virtualenv
source venv/bin/activate

# Run the app manually (web UI mode, default). Stop the service first
# (systemctl stop pattern), and run as the service user so files it
# creates stay owned by `pattern`:
sudo -u pattern venv/bin/python main.py

# Run in CLI mode (the terminal REPL; /addcore lives here)
sudo -u pattern venv/bin/python main.py --cli

# Run in dev mode (dev pages at /dev, admin only)
sudo -u pattern venv/bin/python main.py --dev

# Install / update dependencies
sudo -u pattern venv/bin/pip install -r requirements.txt

# Check installed packages
pip list
pip freeze
```

---

## SQLite

```bash
# Open the database
sqlite3 /opt/pattern/data/pattern.db

# Common commands (inside sqlite3):
#   .tables                 list tables
#   .schema memories        show a table's schema
#   PRAGMA integrity_check; verify database health
#   SELECT username, display_name FROM users;   accounts
#   .quit                   quit

# Quick integrity check from the shell
sqlite3 /opt/pattern/data/pattern.db "PRAGMA integrity_check;"
```

---

## Nginx

```bash
# Test config before reloading
nginx -t

# Reload config (no downtime)
systemctl reload nginx

# Restart fully
systemctl restart nginx

# View error log
tail -100 /var/log/nginx/error.log

# View access log
tail -100 /var/log/nginx/access.log
```

---

## Firewall (UFW)

```bash
ufw status                  # show rules
ufw allow 80/tcp            # open HTTP
ufw allow 443/tcp           # open HTTPS
ufw deny 8080               # block a port
ufw reload
```

---

## Disk, Memory, Processes

```bash
# Disk usage
df -h                       # filesystem overview
du -sh /opt/pattern         # size of project directory
du -sh /opt/pattern/*       # size of each subfolder

# Memory
free -h

# CPU / process overview
top                         # live (press q to quit)
htop                        # nicer live view (if installed)

# Find what's using a port
lsof -i :8080
ss -tlnp | grep 8080

# Kill a process by PID
kill <PID>
kill -9 <PID>               # force kill
```

---

## Files & Navigation

```bash
# Navigate
cd /opt/pattern
ls -la                      # list all files with details
ls -lah                     # same, with human-readable sizes

# Search for files by name
find /opt/pattern -name "*.py" | head -20

# Search file contents
grep -r "search_term" /opt/pattern --include="*.py"
grep -rn "search_term" .    # -n shows line numbers

# Tail a file (last 50 lines)
tail -50 /opt/pattern/logs/diagnostic.log

# Follow a file live
tail -f /opt/pattern/logs/diagnostic.log

# Edit a file
nano /opt/pattern/.env
```

---

## SSL / Certbot

```bash
# Get or renew certificate
certbot --nginx -d yourdomain.com

# Check certificate status
certbot certificates

# Test auto-renewal
certbot renew --dry-run
```

---

## Common Workflows

### Update to new code

```bash
cd /root/pattern-source
git pull
sudo ./deploy/setup.sh             # keeps .env and data; restarts the service
journalctl -u pattern -f           # watch it come up
```

### Index existing files for search (`search_files`)

Files the AI writes are indexed as it goes. This script indexes files that
were put into `data/files/` some other way, and repairs files indexed while
the embedding model was unavailable (the health check names those). Safe to
rerun any time:

```bash
cd /opt/pattern
sudo -u pattern venv/bin/python scripts/backfill_document_index.py
```

### Quick health check

```bash
systemctl status pattern
systemctl status nginx
df -h
free -h
```

### Debug a crash

```bash
journalctl -u pattern -n 200 --no-pager
# or run manually to see full traceback:
systemctl stop pattern
cd /opt/pattern
sudo -u pattern venv/bin/python main.py
```

### Edit environment variables

```bash
nano /opt/pattern/.env
systemctl restart pattern          # pick up changes
```
