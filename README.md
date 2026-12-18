# Project Hours

A time tracker in one HTML page, with Jira worklog logging that works like
`~/jira_worklog_integration` (`logwork`), without Toggl.

![Project Hours](images/ProjectHousr1.jpeg)

## Screenshots

| Light | Dark |
| --- | --- |
| ![Project Hours in light mode](images/screenshot-light.png) | ![Project Hours in dark mode](images/screenshot-dark.png) |

The button at the top right switches between Auto, Light and Dark (see [Settings](#settings)).

## Run it

```bash
./install.sh            # runs server.py in the background, now and at every login
./install.sh uninstall  # stops it again (your data stays)
```

Then open http://127.0.0.1:8765 and make it an app:

- Chrome: the install icon in the address bar, or ⋮ → Cast, save and share → Install page as app.
- Safari: File → Add to Dock.

It gets its own window and Dock icon. No claude.ai account is involved.
To run it by hand instead: `python3 server.py`.

`server.py` uses only the Python standard library. It:

- serves `project-hours.html`
- stores your data in `~/.project-hours/data.json`, with a daily copy in `~/.project-hours/backups/` (the last 60 are kept)
- reads its settings from `~/.project-hours/config.json`
- talks to `https://jira.example.com` as `$USER@example.com`

It fetches the Jira password the way `config.json` says (see [Settings](#settings)),
once per server run. To skip that, set `JIRA_PASSWORD`.
If Jira rejects the login, the server stops trying until you press **Reconnect**,
so a wrong password can't lock your account behind a CAPTCHA.

Opened any other way (as a file, or as the claude.ai artifact), the page still
works as a plain tracker, without the Jira features.

## Projects and Jira issues

The project list follows the day you're looking at. It shows:

- **Pinned** projects (★), every day. Use ☆ on a row to pin the few you use daily.
- Projects with time on that day, or that you added or picked for it.
- **Recent**, folded: projects used in the 7 days before. **Add** puts one on
  the day, **Start** starts it straight away.

Everything else is out of sight until you type in the field under the list:
your own projects are listed first, then Jira issues.

- Type an issue key (`PROJ-12345`) or search words in the project field. Pick a
  result to add the issue as a project. With the field empty, it lists the
  issues you viewed recently.
- **Manage** lets you link any project to an issue key, and lists the
  `customProjects` shortcuts from `config.json` (Teammøde, Ferie, and so on) so
  you can add them with one click.

## Logging to Jira

The **Jira** panel shows the selected day, one line per issue:

1. Press **Check Jira**. It compares your time with your own worklogs on each
   issue that day.
2. **Not in Jira**: pick the BC project and activity, then press **Log**. The
   activity list offers the issue's default, the one you used last time, and
   the ones other people used on the issue. **Another BC project…** searches
   all BC projects.
3. **Jira has …** (a different amount): **Replace** adds one new worklog and
   then deletes the old ones, as `--answer-yes-to update-jira-worklog` does.

Each worklog gets one work description. The field starts with the entries'
notes (joined with " & " if they differ) and you can change it before
logging; that doesn't change the notes. It can't be empty and must fit in 50
characters.

Durations are rounded up to the whole minute, with the minimum set in the
panel (5 minutes by default, like the `logwork` wrapper). Projects linked to
the same issue are added together. A running timer isn't included until you
stop it.

## Status at the top

**Today** and **Week** say "all in Jira", or how many issue-days still differ
from Jira ("to log") and how many projects with time aren't linked to an issue
("not linked"). The week counts Monday up to today. Click one to jump to that
day (for the week, the first day with something missing) and check it. The
status refreshes when Jira is checked or logged to, when the window gets
focus, and every 5 minutes.

## Settings

Settings live in `~/.project-hours/config.json`:

```json
{
  "jiraUrl": "https://jira.example.com",
  "jiraUser": "you@example.com",
  "jiraPassword": { "onepassword": "<1Password item ID>" },
  "customProjects": {
    "Teammøde": "PROJ-1234",
    "Ferie": "PROJ-5678"
  },
  "theme": "auto"
}
```

`jiraPassword` takes one of:

| Form | Gets the password with |
| --- | --- |
| `{ "onepassword": "<item ID>" }` | `op item get <ID> --fields password --reveal` |
| `{ "lastpass": "<item ID>" }` | `lpass show <ID> --password` |
| `{ "command": ["prog", "arg", …] }` | any command that prints the password |
| `{ "token": "<personal access token>" }` | the token itself (the file is kept readable only by you) |

The server writes the file on first start. If it finds
`~/jira_worklog_integration/config.py`, it copies `CUSTOM_PROJECTS` and the
password settings from there, once; after that it doesn't read that folder.

`theme` sets the colour scheme: `"auto"` (the default) follows macOS
(System Settings → Appearance), `"light"` and `"dark"` fix it. Reload the page
to apply a change. The theme button in the header (Auto → Light → Dark) writes
the same setting, so the file and the button always agree. Opened without the
server, the button saves its choice in that browser instead.

Changes to `jiraPassword` and `customProjects` apply right away (press
**Reconnect** for a new password); `jiraUrl` and `jiraUser` need a server restart.

Environment variables override the file:

| Variable | Default |
| --- | --- |
| `PROJECT_HOURS_PORT` | `8765` |
| `PROJECT_HOURS_DATA` | `~/.project-hours` (where `config.json` lives) |
| `JIRA_URL` | `jiraUrl`, else `https://jira.example.com` |
| `JIRA_USER` | `jiraUser`, else `$USER@example.com` |
| `JIRA_PASSWORD` | fetched as `jiraPassword` says |
| `JIRA_WORKLOG_INTEGRATION` | `~/jira_worklog_integration`, only for the one-time import |
