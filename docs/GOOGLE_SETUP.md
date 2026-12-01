# Connecting Gmail, Google Calendar and Drive backup

These three are optional. They are more work than the other extras because
Google requires you to register a small "app" of your own before any program
may touch your account. You do that once, in Google Cloud. It is free.

What your AI can do once connected:

| Service | What it allows |
|---|---|
| Gmail | Read, search, send and label email. |
| Google Calendar | Read and create events. |
| Drive backup | A daily backup of Pattern's database and files to a folder in your Drive. It can only see files it created itself. |

## Part 1: create the credentials file (about ten minutes, once)

Google rearranges these screens from time to time. The names of the steps
stay the same even when the menus move.

1. Go to <https://console.cloud.google.com/> and sign in with the Google
   account you want your AI to use.
2. **Create a project.** Use the project menu at the top, *New project*, and
   name it anything (for example "Pattern").
3. **Enable the APIs you want.** In *APIs & Services*, *Library*, search for
   and enable each one you plan to use: **Gmail API**, **Google Calendar
   API**, **Google Drive API**.
4. **Set up the consent screen.** In *APIs & Services*, *OAuth consent
   screen* (also shown as *Google Auth Platform*): choose **External**, give
   the app a name, and enter your own email address where asked. Under
   *Audience* or *Test users*, add your own Google address as a test user.
5. **Create the client.** In *APIs & Services*, *Credentials*: *Create
   credentials*, *OAuth client ID*, application type **Desktop app**. Then
   **download the JSON file**.

The application type matters: it must be *Desktop app*. Pattern refuses a
*Web application* file and tells you so.

## Part 2: connect

In the Pattern folder:

```bash
./pattern google --credentials ~/Downloads/client_secret_XXXX.json
```

(On Windows: `.\pattern google --credentials "C:\Users\you\Downloads\client_secret_XXXX.json"`.)

It asks which services to connect. For each one a Google sign-in page opens
in your browser:

1. Choose your account.
2. Google warns that the app is not verified. That is expected: it is your
   own app. Choose *Advanced*, then *Go to (your app name)*.
3. Allow the access it asks for.

The command saves a token for each service in the `data` folder and switches
the service on in `.env`. Restart Pattern (`pattern stop`, `pattern start`)
and your AI has the new tools.

## Stop the weekly sign-in

While your Google Cloud project is in **Testing** status, Google expires the
sign-in after seven days and your AI loses access until you run
`pattern google` again. To make it last: on the consent screen page
(*Audience*), choose **Publish app** so the status reads *In production*.
You do not need to submit it for verification for personal use. The "not
verified" warning still appears when you sign in, and that is fine.

## On a server with no screen

A server cannot open a browser, so use one of these.

**Connect at home, then copy.** Install Pattern on your own computer (or use
an existing home install), run `pattern google` there, then copy these files
from its `data` folder to `/opt/pattern/data/` on the server, and set the
matching switches to `true` in `/opt/pattern/.env`:

| File | Switch |
|---|---|
| `Calendar_Google_Credentials.json` | (needed by all three) |
| `Gmail_Google_Token.json` | `GMAIL_ENABLED` |
| `Calendar_Google_Token.json` | `GOOGLE_CALENDAR_ENABLED` |
| `Drive_Google_Token.json` | `GOOGLE_DRIVE_BACKUP_ENABLED` |

Make them readable only by the service user, then restart:

```bash
sudo chown pattern:pattern /opt/pattern/data/*Google*.json
sudo chmod 600 /opt/pattern/data/*Google*.json
sudo systemctl restart pattern
```

**Or connect through an SSH tunnel.** Log in to the server with a tunnel for
port 8765, then run the command with `--no-browser`. It prints an address to
open in the browser on your own computer:

```bash
ssh -L 8765:localhost:8765 you@your-server
sudo -u pattern /opt/pattern/pattern google --no-browser --credentials /path/to/client_secret.json
sudo systemctl restart pattern
```

## If it does not work

| What you see | Cause |
|---|---|
| "Access blocked" or "has not completed the Google verification process" | Your Google address is not listed as a test user (Part 1, step 4), or you signed in with a different account. |
| An error naming an API that "has not been used in project" or "is disabled" | That API is not enabled in your project (Part 1, step 3). Enable it, wait a minute, and run `pattern google` again. |
| It worked, then stopped after a week | The project is still in Testing. See [Stop the weekly sign-in](#stop-the-weekly-sign-in). |
| "is a 'Web application' client" | Create a new OAuth client of type *Desktop app* and download that file. |

To disconnect a service, set its switch to `false` in `.env`, delete its
token file from `data`, and restart. To revoke access entirely, remove the
app at <https://myaccount.google.com/permissions>.
