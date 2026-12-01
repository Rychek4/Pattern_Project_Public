# Pattern Project — VPS Setup Guide

## Complete Deployment on Ubuntu 24.04 (DigitalOcean)

This guide walks through every step of deploying Pattern Project on a fresh DigitalOcean
droplet, from creating the server to verifying a running, secured system. Any Ubuntu 24.04
VPS works the same way; only the control-panel steps differ. It is written for a
**personal deployment** (one person or one household) and prioritizes practical security
over enterprise-grade hardening.

This is a new install: it starts with an empty database, no accounts and no memory. You
create your own account in Step 5 and give your AI its name and identity yourself.

**Time estimate:** 30–45 minutes for a first-time setup.

---

## Table of Contents

1. [Before You Start — What You'll Need](#1-before-you-start--what-youll-need)
2. [Create the Droplet](#2-create-the-droplet)
3. [Initial Server Hardening](#3-initial-server-hardening)
4. [Deploy Pattern Project](#4-deploy-pattern-project)
5. [Configure Environment and Create Your Account](#5-configure-environment-and-create-your-account)
6. [Configure Nginx and SSL](#6-configure-nginx-and-ssl)
7. [Start Pattern](#7-start-pattern)
8. [Verify the Deployment](#8-verify-the-deployment)
9. [Set Up Backups](#9-set-up-backups)
10. [Set Up Log Rotation](#10-set-up-log-rotation)
11. [Ongoing Maintenance](#11-ongoing-maintenance)
12. [Troubleshooting](#12-troubleshooting)
13. [Quick Reference](#13-quick-reference)

---

## 1. Before You Start — What You'll Need

Gather these before touching the server:

| Item | Where to get it | Required? |
|------|----------------|-----------|
| **DigitalOcean account** | [digitalocean.com](https://www.digitalocean.com/) | Yes |
| **Domain name** | Any registrar (Namecheap, Cloudflare, etc.) | Yes (for HTTPS) |
| **Anthropic API key** | [console.anthropic.com](https://console.anthropic.com/) | Yes |
| **Gemini API key** | [aistudio.google.com/apikey](https://aistudio.google.com/apikey) | Only for voice, or to pick a Gemini model in the UI |
| **SSH key pair** | `ssh-keygen -t ed25519` on your local machine | Yes |
| **Telegram bot token + chat ID** | @BotFather on Telegram | Only if using Telegram |

**Choose three things now:** a username and a strong password for your web UI login
(a random passphrase works well — e.g., `openssl rand -base64 24` on your local machine),
and a name for your AI.

> **Windows users:** This guide works from Windows 10/11. You'll SSH into the Ubuntu
> VPS and run server commands there — your local OS doesn't matter for those. The few
> commands you run locally (SSH, SCP, DNS checks) all work in **PowerShell** or
> **Windows Terminal**, which ship with Windows 11. Substitutions:
>
> | Guide shows (Linux/Mac) | Windows equivalent |
> |---|---|
> | `ssh-keygen -t ed25519` | Same — works in PowerShell |
> | `scp -r ./files root@IP:/path` | Same — works in PowerShell (use `\` paths) |
> | `openssl rand -base64 24` | Use `python -c "import secrets; print(secrets.token_urlsafe(24))"` or generate in the VPS after you SSH in |
> | `dig +short domain.com` | `nslookup domain.com` |

---

## 2. Create the Droplet

### 2.1 Droplet Settings

Log in to DigitalOcean and create a new Droplet with these settings:

| Setting | Value |
|---------|-------|
| **Image** | Ubuntu 24.04 (LTS) x64 |
| **Plan** | Regular (shared CPU) — **2 vCPU, 4 GB RAM, 80 GB SSD** minimum |
| **Region** | Closest to you (latency matters for interactive use) |
| **Authentication** | SSH key (add your public key) |
| **Hostname** | Something memorable, e.g. `pattern` |

> **Why 4 GB RAM?** Pattern loads a sentence-transformer embedding model (~200 MB) plus
> the Python runtime, FastAPI, and background services. 2 GB will work but may swap under
> load. 4 GB gives comfortable headroom.

### 2.2 Point Your Domain

After the droplet is created, note its **public IP address**. Go to your domain registrar
and create an **A record**:

```
Type: A
Name: @ (or a subdomain like "pattern")
Value: <YOUR_DROPLET_IP>
TTL: 300
```

DNS propagation can take a few minutes to a few hours. You can check with:

```bash
dig +short your-domain.com
```

Continue with server setup while DNS propagates — you'll need it working by Step 6.

---

## 3. Initial Server Hardening

SSH into your new droplet:

```bash
ssh root@<YOUR_DROPLET_IP>
```

### 3.1 System Updates

```bash
apt update && apt upgrade -y
```

### 3.2 UFW Firewall

This is the single most important hardening step. Bots scan every DigitalOcean IP
within hours of provisioning.

```bash
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp    # SSH
ufw allow 80/tcp    # HTTP (for certbot + redirect to HTTPS)
ufw allow 443/tcp   # HTTPS
ufw enable
```

Verify:

```bash
ufw status
```

You should see three ALLOW rules and everything else denied.

> **Important:** Port 8080 (FastAPI web server) is intentionally NOT opened. It is accessed
> only through nginx on localhost. The firewall ensures it is never exposed to the internet.

### 3.3 fail2ban

Protects SSH from brute-force attacks. The defaults are good enough:

```bash
apt install -y fail2ban
systemctl enable fail2ban
systemctl start fail2ban
```

Verify it's running:

```bash
fail2ban-client status sshd
```

### 3.4 (Optional) Create a Non-Root SSH User

For extra security, you can create a personal admin user and disable root SSH login.
This is standard practice but not strictly required for a personal server.

```bash
adduser yourname
usermod -aG sudo yourname
# Copy your SSH key to the new user
rsync --archive --chown=yourname:yourname ~/.ssh /home/yourname
```

Then edit `/etc/ssh/sshd_config`:
```
PermitRootLogin no
```

And restart SSH: `systemctl restart sshd`

> **Test the new user login in a separate terminal before closing your root session.**

---

## 4. Deploy Pattern Project

### 4.1 Get the Code onto the Server

**Option A: Clone from Git** (recommended)

```bash
apt install -y git
git clone https://github.com/your-username/pattern.git /root/pattern-source
```

**Option B: SCP from your local machine**

From your local machine:
```bash
scp -r /path/to/pattern root@<YOUR_DROPLET_IP>:/root/pattern-source
```

### 4.2 Run the Setup Script

The setup script does the whole install and asks you a few questions along
the way.

```bash
cd /root/pattern-source
sudo ./deploy/setup.sh
```

**What it does, in order:**
1. Asks for your domain name
2. Installs system packages (Python 3, nginx, certbot, rsync, sqlite3)
3. Creates a `pattern` system user with its home at `/opt/pattern`
4. Copies the project files to `/opt/pattern` (never touching an existing
   `.env`, `data/`, `logs/` or `backups/` there)
5. Creates the Python environment and installs the pinned libraries
6. Runs the setup questions: your AI's name and yours, your login, the
   Anthropic API key, time zone, lean or full, and the optional extras. It
   writes `/opt/pattern/.env` and creates your account with its password
7. Installs the nginx site for your domain
8. Installs, enables and starts the `pattern` systemd service
9. Offers to get the HTTPS certificate with certbot

Keep the source directory. The script copies the files into `/opt/pattern`
without the `.git` directory, so updates are pulled into the source directory
and copied across (see [11.1](#111-updating-pattern)).

The script is safe to run again: it keeps your settings and data, and the
questions show your current answers as defaults.

### 4.3 Install Playwright (for Browser Delegation)

If you plan to use the browser delegate (a sub-agent that drives a headless browser, for sites that have no API):

```bash
# 1. System libraries — as ROOT. install-deps installs OS packages, so it
#    cannot run as the service user. Once per machine, or when a new Chromium
#    build needs a newer library.
/opt/pattern/venv/bin/playwright install-deps chromium

# 2. Browser — as the SERVICE user, with HOME set EXPLICITLY.
sudo -u pattern env HOME=/opt/pattern /opt/pattern/venv/bin/playwright install chromium

# 3. Verify it landed where the service will look for it.
ls /opt/pattern/.cache/ms-playwright/
```

**Set `HOME` explicitly — do not rely on `sudo -u` to do it.** Playwright
resolves its browser cache from `$HOME/.cache/ms-playwright` (unless
`PLAYWRIGHT_BROWSERS_PATH` is set). Whether `sudo -u pattern` rewrites `HOME`
to the target user's home depends on the `always_set_home` sudoers setting,
which is not on by default — so without `env HOME=...` the install can
silently land in `/root/.cache/ms-playwright`, and the service fails with
exactly the error this step is meant to prevent. The same trap applies to
running `playwright install` from a root shell that happens to have the venv
activated: it is `HOME`, not the current directory or the venv, that decides
where the browser goes.

Confirm the browser actually runs as the service user before restarting
anything. This needs no network, so it isolates "browser installed and
launchable" from every other failure:

```bash
sudo -u pattern env HOME=/opt/pattern /opt/pattern/venv/bin/python -c "
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.launch(headless=True, args=['--no-sandbox'])
    pg = b.new_page(); pg.set_content('<title>ok</title>')
    print('browser OK:', pg.title()); b.close()
"
```

This installs a headless Chromium browser. Skip if you don't need browser automation.

**Re-run the browser install after every Playwright version bump — this is not
one-time setup.** Playwright pins an exact Chromium revision per package
version, and the browser directory is revision-scoped. Upgrading the pip package therefore invalidates a browser
that was correctly installed for the previous pin: the old revision stays on
disk, unused, and the delegate fails at launch with

```
BrowserType.launch: Executable doesn't exist at
.../ms-playwright/chromium_headless_shell-<new revision>/...
```

So any deploy that changes the `playwright` pin in `requirements.txt` needs
`playwright install chromium` alongside `pip install -r requirements.txt`.

Disk is self-managing: `playwright install` prunes revisions no longer
referenced by any installed Playwright package, so the upgrade reclaims what
it replaces, printing a `Removing unused browser at ...` line for each.

Budget ~300 MB transient for the download (Chromium plus its headless
shell). No manual `playwright uninstall` is needed. The one case where stale
revisions DO accumulate is a `PLAYWRIGHT_BROWSERS_PATH` pointing at a shared
directory that `playwright install` never writes to — the prune only covers
the cache it manages.

---

## 5. Configure Environment and Create Your Account

The setup script did this for you. Your answers are in `/opt/pattern/.env`
(readable only by the `pattern` user), and your account exists with the
password you chose.

### 5.1 Changing settings later

Either run the questions again:

```bash
sudo -u pattern /opt/pattern/pattern setup --where vps --domain your-domain.example.org
sudo systemctl restart pattern
```

or edit the file directly and restart:

```bash
sudo -u pattern nano /opt/pattern/.env
sudo systemctl restart pattern
```

`.env.example` in the same folder documents every setting.
[Appendix A](#appendix-a-feature-toggles-reference) lists the feature
switches. To switch between the lean and full profiles:

```bash
sudo -u pattern /opt/pattern/pattern profile full     # or: lean
sudo systemctl restart pattern
```

### 5.2 More accounts

The account you created during setup is the admin. Add other people with:

```bash
cd /opt/pattern
sudo -u pattern venv/bin/python scripts/manage_users.py add jordan "Jordan"
sudo -u pattern venv/bin/python scripts/manage_users.py set-password jordan
```

### 5.3 Credential files

Files that hold secrets must be readable only by the `pattern` user. The
installer sets this for `.env`. If you copy other secret files onto the
server (for example Google tokens, see [`../GOOGLE_SETUP.md`](../GOOGLE_SETUP.md),
or `credentials.toml` for the browser delegate), do the same:

```bash
sudo chown pattern:pattern /opt/pattern/credentials.toml
sudo chmod 600 /opt/pattern/credentials.toml
```

---

## 6. Configure Nginx and SSL

The setup script installed the nginx site for your domain
(`/etc/nginx/sites-available/pattern`) and offered to run certbot. If you
skipped the certificate, or it failed because DNS had not caught up yet, run
it when the domain points at the server:

```bash
sudo certbot --nginx -d your-domain.example.org --redirect
```

Certbot adds the certificate and the HTTP-to-HTTPS redirect to the nginx
site by itself, and renews the certificate automatically.

### 6.1 What the Nginx Config Provides

- A reverse proxy to Pattern on `127.0.0.1:8080`, which is not reachable
  from outside directly
- WebSocket support with long timeouts for the chat and live voice
- Request rate limits on the login and voice routes (the app also limits
  failed logins itself)
- A 30 MB upload limit, matching the app's
- The published blog and Dispatch are served by the app through the same
  proxy

---

## 7. Start Pattern

The setup script started the service and enabled it at boot. To control it:

```bash
sudo systemctl status pattern      # is it running
sudo systemctl restart pattern     # after changing .env
sudo systemctl stop pattern        # stop (waits for a memory write to finish)
sudo journalctl -u pattern -f      # follow the log
```

The first start downloads a small model (about 90 MB), so give it a few
minutes before the site answers.

---

## 8. Verify the Deployment

Run through this checklist to confirm everything is working:

### 8.1 Service Status

```bash
sudo systemctl status pattern
sudo systemctl status nginx
```

Both should show `active (running)`.

### 8.2 Health Endpoints

```bash
# FastAPI health (internal — via localhost)
curl http://127.0.0.1:8080/health

# Public HTTPS (via nginx)
curl -I https://your-domain.com
```

### 8.3 Web UI

Open `https://your-domain.com` in your browser. You should see the login page.
Log in with the username and password you created in Step 5.3. If the chat opens with no
login page, no account has a password yet: go back to Step 5.3.

Your AI starts with an empty memory. See "A new install is a blank slate" in the
[README](../../README.md#a-new-install-is-a-blank-slate) for how to give it an identity.

### 8.4 SSL Certificate

```bash
# Check certificate details
echo | openssl s_client -connect your-domain.com:443 2>/dev/null | openssl x509 -noout -dates
```

### 8.5 Firewall

```bash
# Confirm only SSH, HTTP, and HTTPS are open
sudo ufw status

# Confirm internal ports are NOT reachable from outside
# (Run this from your LOCAL machine, not the server)
curl http://<YOUR_DROPLET_IP>:8080   # Should timeout/refuse
```

---

## 9. Set Up Backups

**This is the most important maintenance task.** The database holds every memory and
conversation, and nothing else can rebuild it.

### 9.1 What to Back Up

| File | Priority | Why |
|------|----------|-----|
| `/opt/pattern/data/pattern.db` | **CRITICAL** | All memories, conversations, sessions, embeddings |
| `/opt/pattern/.env` | HIGH | Your configuration (API keys, passwords) |
| `/opt/pattern/data/credentials.toml` | MEDIUM | Service login credentials (if used) |
| `/opt/pattern/data/files/` | HIGH | Everything the AI has written to its file storage |
| `/opt/pattern/data/user_settings.json` | LOW | Voice and model preferences (easy to recreate) |

### 9.2 Simple Daily Backup with Cron

This creates a daily SQLite backup using `.backup` (safe even while Pattern is running)
and keeps the last 7 days. It needs the `sqlite3` command-line tool, which the setup
script does not install:

```bash
sudo apt install -y sqlite3

sudo tee /opt/pattern/scripts/backup.sh > /dev/null << 'BACKUP'
#!/usr/bin/env bash
# Pattern Project — Daily Database Backup
set -euo pipefail

BACKUP_DIR="/opt/pattern/backups"
DB_PATH="/opt/pattern/data/pattern.db"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
KEEP_DAYS=7

mkdir -p "$BACKUP_DIR"

# Use SQLite's .backup command (safe for WAL-mode databases)
sqlite3 "$DB_PATH" ".backup '$BACKUP_DIR/pattern_${TIMESTAMP}.db'"

# Remove backups older than KEEP_DAYS
find "$BACKUP_DIR" -name "pattern_*.db" -mtime +${KEEP_DAYS} -delete

echo "Backup complete: pattern_${TIMESTAMP}.db"
BACKUP

sudo chmod +x /opt/pattern/scripts/backup.sh
sudo chown pattern:pattern /opt/pattern/scripts/backup.sh
sudo mkdir -p /opt/pattern/backups
sudo chown pattern:pattern /opt/pattern/backups
```

Add to pattern user's crontab:

```bash
sudo -u pattern crontab -e
```

Add this line (runs daily at 3 AM):

```cron
0 3 * * * /opt/pattern/scripts/backup.sh >> /opt/pattern/logs/backup.log 2>&1
```

### 9.3 (Optional) Off-Server Backups with DigitalOcean Spaces

For extra safety, push backups off the server. Install the `s3cmd` tool:

```bash
apt install -y s3cmd
s3cmd --configure   # Enter your DO Spaces credentials
```

Add to the backup script (after the sqlite3 line):

```bash
s3cmd put "$BACKUP_DIR/pattern_${TIMESTAMP}.db" s3://your-bucket-name/pattern-backups/
```

### 9.4 (Alternative) DigitalOcean Droplet Backups

DigitalOcean offers automatic weekly droplet snapshots for 20% of the droplet cost.
Enable under **Droplet → Backups** in the DO control panel. This backs up the entire
server image, not just the database.

### 9.5 (Optional) Google Drive Backups

Pattern can upload compressed backups directly to Google Drive. Each backup is
a `.tar.gz` archive containing the SQLite database snapshot and the entire
`data/files/` directory (everything in the AI's file storage). Uses the `drive.file`
scope so it can only see files it created — it cannot access any of your
personal Drive files.

**One-time setup:**

1. In [Google Cloud Console](https://console.cloud.google.com), create a project
   (or use the one you set up for Google Calendar, if you did).
2. Enable the **Google Drive API** (APIs & Services → Library → search "Drive").
3. Create an OAuth client and save its credentials file as
   `/opt/pattern/data/Calendar_Google_Credentials.json` (the default path; the same
   file serves the calendar integration).
4. Set the following in your `.env`:

```bash
GOOGLE_DRIVE_BACKUP_ENABLED=true
# These defaults are usually fine:
# GOOGLE_DRIVE_BACKUP_CREDENTIALS_PATH=data/Calendar_Google_Credentials.json
# GOOGLE_DRIVE_BACKUP_TOKEN_PATH=data/Drive_Google_Token.json
# GOOGLE_DRIVE_BACKUP_FOLDER_NAME=Pattern Backups
# GOOGLE_DRIVE_BACKUP_RETENTION_COUNT=7
```

5. On first use, the OAuth consent flow needs a browser. After consent, the
   token is saved and auto-refreshes (no browser needed again).

**Running a backup** (from the Pattern project directory):

```bash
cd /opt/pattern
source venv/bin/activate
python -c "
from communication.drive_backup_gateway import init_drive_backup_gateway, run_drive_backup
init_drive_backup_gateway()
result = run_drive_backup()
print(result)
"
```

**Automated daily backups** — add to the `pattern` user's crontab (`deploy/backup_cron.sh`
wraps the same call if you prefer a script):

```bash
sudo -u pattern crontab -e
# Add this line (runs at 4 AM daily, after the local backup at 3 AM):
0 4 * * * cd /opt/pattern && source venv/bin/activate && python -c "from communication.drive_backup_gateway import init_drive_backup_gateway, run_drive_backup; init_drive_backup_gateway(); print(run_drive_backup())" >> /opt/pattern/logs/drive_backup.log 2>&1
```

Backups are stored in a "Pattern Backups" folder on Drive as `.tar.gz` archives
containing both the database and user files. Old backups beyond the retention
count (default 7) are automatically deleted after each upload.

---

## 10. Set Up Log Rotation

Without log rotation, `diagnostic.log` will eventually fill your disk.

### 10.1 System Logrotate

```bash
sudo tee /etc/logrotate.d/pattern > /dev/null << 'LOGROTATE'
/opt/pattern/logs/diagnostic.log {
    daily
    rotate 7
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
    maxsize 50M
}
LOGROTATE
```

Test it:

```bash
sudo logrotate -d /etc/logrotate.d/pattern
```

The `-d` flag does a dry run — it shows what would happen without actually rotating.

> **Note:** `copytruncate` is used instead of the standard rotate-and-create approach
> because Pattern holds the log file open. This truncates the file in place after
> copying, so Pattern continues writing without needing a restart or signal.

---

## 11. Ongoing Maintenance

### 11.1 Updating Pattern

`/opt/pattern` is a copy, not a git checkout, so pull into the source directory from
Step 4.1 and run the setup script again. It keeps your settings, data and logs,
installs any changed libraries, shows your current answers as defaults, and restarts
the service.

```bash
cd /root/pattern-source
git pull
sudo cp -a /opt/pattern/data /opt/pattern/backups/data-before-update    # a safety copy
sudo ./deploy/setup.sh
sudo journalctl -u pattern -n 30
```

If the update changed the `playwright` version and you use the browser delegate, re-run
the browser install from [4.3](#43-install-playwright-for-browser-delegation).

### 11.2 Monitoring

**Quick status check:**

```bash
# Is Pattern running?
sudo systemctl status pattern

# Recent logs (last 50 lines)
sudo journalctl -u pattern -n 50

# Disk usage
df -h /opt/pattern
du -sh /opt/pattern/data/pattern.db

# Memory usage
free -h
```

**Check from outside the server:**

```bash
curl -s https://your-domain.com/health
```

### 11.3 SSL Certificate Renewal

Certbot sets up automatic renewal via a systemd timer. Certificates renew when they're
within 30 days of expiry. Verify the timer is active:

```bash
sudo systemctl list-timers | grep certbot
```

If you ever need to manually renew:

```bash
sudo certbot renew
sudo systemctl reload nginx
```

---

## 12. Troubleshooting

### Pattern won't start

```bash
# Check what went wrong
sudo journalctl -u pattern -n 100 --no-pager

# Common causes:
# - Missing ANTHROPIC_API_KEY in .env
# - Python dependency not installed
# - Port 8080 already in use
```

### Can't access the web UI

```bash
# Is Pattern running?
sudo systemctl status pattern

# Is nginx running?
sudo systemctl status nginx

# Can you reach the app locally?
curl http://127.0.0.1:8080/health

# Check nginx error log
sudo tail -20 /var/log/nginx/error.log

# Check firewall
sudo ufw status
```

### SSL certificate issues

```bash
# Check certificate status
sudo certbot certificates

# Force renewal
sudo certbot renew --force-renewal
sudo systemctl reload nginx
```

### Database issues

```bash
# Check database integrity (stop Pattern first!)
sudo systemctl stop pattern
sudo -u pattern sqlite3 /opt/pattern/data/pattern.db "PRAGMA integrity_check;"
sudo systemctl start pattern

# Check database size
du -sh /opt/pattern/data/pattern.db*
```

### Can't log in

```bash
# Which accounts exist, and do they have passwords?
sudo -u pattern /opt/pattern/venv/bin/python /opt/pattern/scripts/manage_users.py list

# Reset a password
sudo -u pattern /opt/pattern/venv/bin/python /opt/pattern/scripts/manage_users.py set-password alex
```

Sessions are held in memory, so everyone is logged out when Pattern restarts.

### Out of disk space

```bash
# What's using space?
du -sh /opt/pattern/data/*
du -sh /opt/pattern/logs/*

# Force log rotation
sudo logrotate -f /etc/logrotate.d/pattern

# Clean old backups
ls -la /opt/pattern/backups/
```

---

## 13. Quick Reference

### Service Commands

| Action | Command |
|--------|---------|
| Start Pattern | `sudo systemctl start pattern` |
| Stop Pattern | `sudo systemctl stop pattern` |
| Restart Pattern | `sudo systemctl restart pattern` |
| View Pattern logs | `sudo journalctl -u pattern -f` |
| List accounts | `sudo -u pattern /opt/pattern/venv/bin/python /opt/pattern/scripts/manage_users.py list` |
| Reload nginx | `sudo systemctl reload nginx` |
| Renew SSL | `sudo certbot renew && sudo systemctl reload nginx` |

### Key File Locations

| File | Purpose |
|------|---------|
| `/opt/pattern/.env` | API keys, passwords, feature toggles |
| `/opt/pattern/data/pattern.db` | Main SQLite database (all memories, conversations, accounts) |
| `/opt/pattern/data/files/` | The AI's file storage |
| `/root/pattern-source` | The git checkout that updates are pulled into |
| `/opt/pattern/data/credentials.toml` | Service login credentials for browser delegation |
| `/opt/pattern/logs/diagnostic.log` | Pattern application log |
| `/etc/nginx/sites-available/pattern` | Nginx reverse proxy config |
| `/etc/systemd/system/pattern.service` | Pattern systemd service |
| `/etc/logrotate.d/pattern` | Log rotation config |

### Ports

| Port | Service | Accessible from internet? |
|------|---------|--------------------------|
| 22 | SSH | Yes (via UFW) |
| 80 | HTTP (redirects to 443) | Yes (via UFW) |
| 443 | HTTPS (nginx → Pattern) | Yes (via UFW) |
| 8080 | FastAPI (Web UI + API) | No (localhost only, via nginx) |

### Architecture Diagram

```
Internet
    │
    ▼
┌──────────────────────┐
│  UFW Firewall        │  Only ports 22, 80, 443 open
└──────────┬───────────┘
           │
           ▼
┌──────────────────────┐
│  nginx :443          │  SSL termination, security headers,
│                      │  rate limiting, WebSocket proxy
└──────────┬───────────┘
           │  proxy_pass http://127.0.0.1:8080
           ▼
┌──────────────────────┐
│  Pattern (FastAPI)   │  Web UI, chat, memories, voice
│  :8080 (localhost)   │  Background: pulses, reminders,
│                      │  watches, Telegram, extraction
└──────────┬───────────┘
           │  supervised by
           ▼
┌──────────────────────┐
│  systemd             │  Starts Pattern at boot,
│  (pattern.service)   │  restarts it if it exits with an error
└──────────────────────┘
```

---

## Appendix A: Feature Toggles Reference

All features are configured via environment variables in `.env`. For a VPS deployment,
here's what makes sense to enable vs. disable:

| Feature | Default | VPS Recommendation | Why |
|---------|---------|-------------------|-----|
| `INTENTION_ENABLED` | true | **Keep on** | Reminders, goals, plans |
| `SYSTEM_PULSE_ENABLED` | true | **Keep on** | Autonomous self-prompting |
| `CURIOSITY_ENABLED` | true | **Keep on** | Topic exploration |
| `GROWTH_THREADS_ENABLED` | true | **Keep on** | Long-running growth arcs |
| `WEB_SEARCH_ENABLED` | true | **Keep on** | Claude's built-in web search |
| `WEB_FETCH_ENABLED` | true | **Keep on** | Page fetching |
| `NOVEL_READING_ENABLED` | true | **Keep on** | Literary ingestion |
| `TELEGRAM_ENABLED` | false | Your choice | Requires a bot token; set to true to use Telegram |
| `NEWSPAPER_ENABLED` | true | Your choice | Does nothing until you add feed sources |
| `BLUESKY_ENABLED` | false | Your choice | Requires a Bluesky handle and app password |
| `GMAIL_ENABLED` | false | Your choice | Requires Google OAuth credentials |
| `GOOGLE_CALENDAR_ENABLED` | false | Your choice | Requires Google OAuth credentials |
| `GOOGLE_DRIVE_BACKUP_ENABLED` | false | Your choice | Off-server database backups |
| `VOICE_LIVE_ENABLED` | false | Your choice | Live voice; see [`../VOICE_SETUP.md`](../VOICE_SETUP.md) |
| `IMAGE_RETENTION_DAYS` | 7 | Your choice | Days a shared image stays on disk unless the AI saves it |

## Appendix B: The .env File

`/opt/pattern/.env` holds your settings; the setup script writes it. `.env.example`
in the same folder documents every available variable with comments.

## Appendix C: Systemd Service Hardening

The included `pattern.service` applies these security restrictions:

| Directive | Effect |
|-----------|--------|
| `NoNewPrivileges=yes` | Prevents privilege escalation |
| `ProtectSystem=strict` | Makes `/usr`, `/boot`, `/efi` read-only |
| `ProtectHome=yes` | Makes `/home`, `/root`, `/run/user` inaccessible |
| `ReadWritePaths=/opt/pattern/data /opt/pattern/logs /opt/pattern/backups` | Only these directories are writable |
| `PrivateTmp=yes` | Gives Pattern its own `/tmp` |
| `LimitNOFILE=65535` | Generous file descriptor limit |

Pattern can only write to its `data/`, `logs/`, and `backups/` directories. Everything
else on the filesystem is read-only or invisible to the process.
