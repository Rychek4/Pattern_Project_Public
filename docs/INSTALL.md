# Installing Pattern

Pattern runs on your own machine and talks to Claude through your own
Anthropic account. This page covers installing it on Windows at home, Linux
at home, or a rented Linux server.

## Before you start

- **Python 3.11, 3.12 or 3.13.** The installer finds it, and tells you how to
  get it if it is missing.
- **An Anthropic API key.** Create one at <https://console.anthropic.com/>
  (Settings, API keys). You pay Anthropic for what your AI uses; see
  [Lean or full](#lean-or-full).
- **About 3 GB of free disk space** and an internet connection. The install
  downloads roughly 1 GB of libraries, and the first start downloads a small
  model (about 90 MB) that powers memory search.

## Windows at home

1. Get the Pattern folder onto your computer and put it somewhere with a
   short path that is not synced to the cloud, for example `C:\Pattern`
   (not inside OneDrive or Dropbox).
2. Double-click **`install.cmd`**. If Windows shows a blue "Windows protected
   your PC" box, choose *More info*, then *Run anyway*.
3. Answer the questions (see [The questions](#the-questions)).
4. Open a terminal in the Pattern folder (in File Explorer: right-click an
   empty area, *Open in Terminal*) and run:

   ```powershell
   .\pattern start
   ```

5. Open <http://127.0.0.1:8080> and log in.

If the installer says Python was not found, install it with
`winget install Python.Python.3.12` or from
<https://www.python.org/downloads/windows/> (tick *Add python.exe to PATH*),
then run `install.cmd` again.

## Linux at home

```bash
cd pattern
./install.sh
./pattern start
```

Then open <http://127.0.0.1:8080> and log in. On Ubuntu or Debian you may
first need `sudo apt install python3 python3-venv`.

## A rented server (VPS)

For an install you can reach from anywhere, with HTTPS. You need a server
running Ubuntu 24.04 or Debian 12 and a domain name pointing at it.

```bash
sudo ./deploy/setup.sh
```

The script installs nginx and certbot, copies Pattern to `/opt/pattern`,
asks the same questions, gets an HTTPS certificate and starts Pattern as a
system service. [`deployment/VPS_SETUP_GUIDE.md`](deployment/VPS_SETUP_GUIDE.md)
covers creating the server, the firewall, backups and upkeep.

## The questions

| Question | What it is for |
|---|---|
| Your AI's name, and yours | How you appear to each other in conversation and in memories. Pick names you will keep. |
| Username and password | The login for the web page. The first account is the administrator. |
| Anthropic API key | Tested on the spot, so a typing mistake shows up now and not later. |
| Time zone | Offered from your computer's setting. Used for scheduled activity and for telling your AI the time. |
| Lean or full | How active your AI is when you are not talking to it. See below. |
| Other devices on your home network | Home installs only. Off, Pattern answers on this computer only. On, a phone or tablet on the same network can open it. |
| Extras | Voice, Telegram, blog, newspaper, web browsing. Each is off unless you say yes. |

Run the installer again whenever you want to change an answer. It shows the
current values, keeps what you do not change, and saves the previous
settings as `.env.bak`.

## Lean or full

- **Lean.** Nothing happens in the background. Your AI uses the API only when
  you talk to it.
- **Full.** Your AI also has time of its own: scheduled pulses let it reflect,
  follow its curiosity and act between conversations. This uses the API every
  day whether or not you chat, and the reflective pulses use the most capable
  (and most expensive) models.

Start lean if you are unsure. Switch at any time, then restart:

```bash
./pattern profile full      # or: lean
./pattern stop
./pattern start
```

Reminders you ask your AI to set work on both profiles.

## Everyday commands

Run these in the Pattern folder. On Windows type `.\pattern`, on Linux
`./pattern`.

| Command | What it does |
|---|---|
| `pattern start` | Start Pattern in the background. |
| `pattern stop` | Stop it. It finishes any memory it is writing first, so give it a moment. |
| `pattern status` | Is it running, and on which profile. |
| `pattern doctor` | Check the install and explain anything that is wrong. Start here when something does not work. |
| `pattern run` | Run it in the terminal window, with the log visible. Ctrl+C stops it. |
| `pattern autostart on` | Start Pattern automatically when you log in (`off` to undo). |
| `pattern profile lean` | Switch between lean and full. |
| `pattern setup` | The questions again. |
| `pattern google` | Connect Gmail, Google Calendar or Drive backup. |

On a server, Pattern runs as a system service, so use
`sudo systemctl restart pattern` and `sudo journalctl -u pattern -f` there.

## A new install is a blank slate

Your AI starts with an empty memory and no backstory. Who it is comes from
what you tell it and from what builds up as you talk. If you want to give it
a starting identity, the README section
[A new install is a blank slate](../README.md#a-new-install-is-a-blank-slate)
explains core memories.

## Adding extras later

Everything the installer offers can be switched on afterwards by running
`pattern setup` again. Some need a little more:

- **Newspaper.** After switching it on and starting Pattern once, add your
  news feeds to `data/newspaper/policy.toml`. The file is created with
  commented examples. See [`reference/NEWSPAPER.md`](reference/NEWSPAPER.md).
- **Voice.** Needs a Google Gemini API key (free tier available) from
  <https://aistudio.google.com/apikey>. A browser only allows the microphone
  on `http://127.0.0.1` or over HTTPS, so on a home install voice works on
  the computer running Pattern, and on a server it works everywhere.
  See [`VOICE_SETUP.md`](VOICE_SETUP.md).
- **Telegram.** Create a bot with `@BotFather` in Telegram to get a token.
- **Gmail, Calendar, Drive backup.** These need a Google Cloud project of
  your own. See [`GOOGLE_SETUP.md`](GOOGLE_SETUP.md).

## Keeping it safe

- Everything personal lives in two places: the **`data`** folder (the
  database, files, tokens) and the **`.env`** file (your keys and settings).
  To back up, stop Pattern and copy both.
- Never share `.env` or the `data` folder. They contain your API keys and
  your conversations.
- A home install set to "this computer only" cannot be reached from outside.
  If you allow other devices on your network, anyone on that network sees the
  login page, so keep the password good.

## Updating

1. Stop Pattern (`pattern stop`), and copy `data` and `.env` somewhere as a
   backup.
2. Replace the program files with the new version (with git: `git pull`),
   leaving `data`, `.env` and `venv` in place.
3. Run the installer again (`install.cmd` or `./install.sh`). It installs
   any changed libraries and keeps your answers.
4. `pattern start`.

On a server: put the new version in your source folder and run
`sudo ./deploy/setup.sh` again. It keeps `/opt/pattern/.env` and
`/opt/pattern/data`.

## Removing it

Stop Pattern, run `pattern autostart off` if you turned that on, and delete
the folder. Nothing is installed outside it on a home install.

## When something goes wrong

Run `pattern doctor` first. It checks Python, the libraries, your settings,
the API key, the database, the login, the model download and the port, and
says what to do about each problem. [`KNOWN_ISSUES.md`](KNOWN_ISSUES.md)
lists what is unfinished or untested in this version.

| What you see | What to do |
|---|---|
| "Python was not found", or the Microsoft Store opens | Install Python as described under [Windows at home](#windows-at-home). The `python` that opens the Store is a placeholder. |
| The install fails while downloading libraries | Check the internet connection and run the installer again; it continues where it stopped. On Windows a very long folder path can also cause this: move the folder to `C:\Pattern`. |
| An error mentioning a DLL, `WinError 126` or `WinError 1114` when starting | Install the Microsoft Visual C++ Redistributable (x64) from Microsoft, then start again. |
| Windows Firewall asks about Python | Allow it on private networks if you chose to reach Pattern from other devices; otherwise you can cancel. |
| "Port 8080 is in use" | Another program has the port. Add `WEB_PORT=8081` to `.env` and open `http://127.0.0.1:8081` instead. |
| The page loads but your AI does not answer | `pattern doctor` tests the API key. Also check your Anthropic account has credit. |
| Pattern says it is running "without memory recall" | The memory model could not be downloaded. Check the connection and restart; it tries again on each start. |
| You forgot your password | Run `pattern setup` again and enter a new one. |
| Something else | `pattern run` shows the log in the window; on a home install the background log is `logs/pattern.out.log`. |
