# SoniScript - Music Management

FastAPI application for MP3-to-LRC transcription, lyric correction, sync
testing, and ID3 tag management.

## Project layout

```
main.py                  the server: transcription, lyrics, tags
cloud_store.py           talks to Supabase (accounts and saved lyrics)
bilibili_metadata.py     reads song details from Bilibili pages
static/                  the web page: index.html, style.css and scripts
tests/                   automated tests and a one-second test clip
supabase_schema.sql      database setup, run in the Supabase SQL Editor
Dockerfile               how Render builds the website
requirements-cloud.txt   packages for the website
requirements.txt         packages for the desktop version
run_app.bat              start the desktop version
run_uat_local.bat        run the website version on this PC with UAT keys
.env.uat.example         template for the keys run_uat_local.bat needs
.github/workflows/       runs the tests on every push
```

## Desktop settings

Set these before starting the desktop version (for example in `run_app.bat`):

| Variable | Default | What it does |
|---|---|---|
| `MUSIC_DIR` | your Windows `Music` folder | Folder that holds the MP3 and LRC files |
| `WHISPER_MODEL` | `small` | Transcription model: `tiny`, `base`, `small`, `medium`, `large-v3` or `large-v3-turbo`. Larger is more accurate but several times slower without a graphics card. The website always uses `large-v3-turbo`. |

## Tests

```
python -m unittest discover -s tests -t .
```

GitHub runs the same tests on every push to `uat` and `main`.

## Lyrics screen

The **Lyrics** tab is where a transcription is checked: listen, correct the
words and fix the timing on one screen.

- A song keeps one file name (`Song.lrc`). Its status shows how far it is:
  **Draft** (fresh from the AI), **Corrected** (words fixed) or **Synced**
  (timing fixed). Files saved by older versions as `_modified.lrc` or
  `_saved.lrc` still open and show the matching status; they are not renamed.
- The first save keeps a copy of the original transcription, so **Revert**
  can bring it back. On the desktop version the copies and statuses live in a
  hidden `.soniscript` folder inside the Music folder.
- On the website the MP3 plays straight from your device; it is not uploaded
  for listening. On the desktop version the MP3 with the same name in the
  Music folder loads by itself.
- **Stamp** sets the marked line to the current play time (tap the button, or
  press Enter; Ctrl+Enter while typing). Ctrl+S saves.

## Environments

| Environment | Where | Git branch | Data |
|---|---|---|---|
| Local (dev) | Your PC, `run_app.bat` | any | Files in your Music folder, local Whisper, no accounts |
| UAT | Second Render web service | `uat` | Separate Supabase project and Groq key |
| Production | `music-management-l6n6.onrender.com` | `main` | Production Supabase project |

Workflow: build on a feature branch, merge it into `uat`, test on the UAT
site, then merge `uat` into `main`. Render deploys each branch to its own
service, so nothing reaches production until it is merged into `main`.

Every site except production shows a badge (`UAT`, `LOCAL`) beside the logo.
The name comes from the `APP_ENV` variable; `/health` also reports it.

### Setting up UAT (one time)

1. **Supabase:** create a second project (for example `soniscript-uat`). In
   **SQL Editor**, run `supabase_schema.sql`. In **Authentication >
   Providers**, enable Anonymous and Email. Google sign-in is optional in UAT;
   it needs the UAT project's callback URL added in Google Cloud.
2. **Groq:** create a second API key at console.groq.com so UAT testing is
   visible separately from production use.
3. **Render:** New > Web Service > this repository, branch `uat`, runtime
   Docker, free instance. Add these environment variables:

   ```text
   APP_ENV=uat
   SUPABASE_URL=https://YOUR_UAT_PROJECT.supabase.co
   SUPABASE_PUBLISHABLE_KEY=YOUR_UAT_PUBLISHABLE_KEY
   GROQ_API_KEY=YOUR_UAT_GROQ_KEY
   RATE_LIMIT_SALT=A_DIFFERENT_LONG_RANDOM_SECRET
   ```

4. **Supabase again:** in **Authentication > URL Configuration**, add the new
   Render URL and `http://localhost:8000` as redirect URLs.
5. Open the UAT URL. The header should show a `UAT` badge, and
   `/health` should return `"environment": "uat"`.

On the production Render service, check that **Branch** is `main`.

### Running cloud mode on your PC

To exercise accounts, quotas and Groq without deploying, copy
`.env.uat.example` to `.env.uat`, fill in the UAT keys, and run
`run_uat_local.bat`. It serves the cloud version at `http://localhost:8000`
against the UAT Supabase project. Never put production keys in this file.

### Local music folder

Local mode reads and writes your Windows `Music` folder. Set the `MUSIC_DIR`
environment variable to use another folder, for example when testing.

### Changing the database

When `supabase_schema.sql` changes, run it in the UAT project first, test,
then run it in the production project before merging to `main`.

## Cloud account setup

1. Create a Supabase project.
2. In **SQL Editor**, run `supabase_schema.sql` from this repository.
3. In **Authentication > Providers**, enable Anonymous and Google. Configure
   Google's client ID/secret and enable manual identity linking so guests can
   retain their files when upgrading.
4. Enable email authentication and use email OTP. Configure production SMTP;
   Supabase's default sender is intended only for testing.
5. Add these Auth redirect URLs:
   - `http://localhost:8000`
   - `https://music-management-l6n6.onrender.com`
6. In **Authentication > Email Templates**, ensure the **Change email address**
   and **Reset password** buttons link to `{{ .ConfirmationURL }}`. Do not use
   `{{ .SiteURL }}` for these buttons because it discards the action-specific
   redirect and makes the link behave like an ordinary sign-in link.
7. Add these Render environment variables:

   ```text
   SUPABASE_URL=https://YOUR_PROJECT.supabase.co
   SUPABASE_PUBLISHABLE_KEY=YOUR_PUBLISHABLE_KEY
   GROQ_API_KEY=YOUR_EXISTING_GROQ_KEY
   RATE_LIMIT_SALT=A_LONG_RANDOM_SECRET
   ```

Never expose a Supabase service-role key in browser code. This application
uses the caller's JWT for database requests so Row Level Security enforces
ownership.

## Cloud policies

- Guest: 3 transcriptions/day, 10 minutes maximum per file, 7-day retention.
- Registered: 10 transcriptions/day, 15 minutes maximum per file.
- All uploads: MP3 only and 25 MB maximum.
- MP3 data is temporary. Only LRC text and metadata are persisted.

`supabase_schema.sql` schedules a daily cleanup (03:15 UTC) that deletes guest
files older than 7 days and usage records older than 30 days.
