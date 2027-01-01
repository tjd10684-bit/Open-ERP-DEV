# Open ERP server setup

Text screens that install and watch Open ERP's Linux server. They run in the SSH window, so
nobody has to type the install guide's commands by hand.

- **Install** works through the steps of [the Linux server guide](../../docs/linux-server-install.md).
  Each step first looks at the server and shows what is already done and the exact commands
  Enter would run. Running a step twice is safe: only what is still missing runs.
- **Dashboard** shows live CPU, memory, disk and temperature, and Open ERP's service, database,
  backups and firewall.

Steps 1 to 12 work today: Ubuntu, PostgreSQL, account and folders, Open ERP, database
connection, moving the workspace, first administrator, document folder, HTTPS certificate,
server settings, firewall and starting the server. Steps 13 to 15 point to the guide's sections
until they are added.

Steps 5 to 8 and 10 first check that the API uses the guide's database. If
`/etc/open-erp/api.env` sends it elsewhere (`APPDATA` for a
[staged profile](../../docs/linux-server-install.md#making-a-staged-copy-the-standard-setup), or
`OPEN_ERP_DATABASE_PATH`), they say which database it uses and offer no changes, and the
dashboard shows a **Setup: custom** row. Step 7 also reads accounts still in the 0.4 layout;
the server updates them at the next sign-in.

In the steps, Enter runs the highlighted step, `r` checks it again (for example after copying a
file from a PC), `s` moves to the next one and `l` shows the log. On step 9, `c` copies the
connection code to the clipboard of the PC you're connecting from. If your terminal doesn't
allow that, hold Shift and select the code with the mouse.

## Starting it on the server

The screens come with each release. After downloading the code (guide step 4):

```bash
sudo python3 /opt/open-erp/code/packaging/linux/open-erp-setup.py
```

The first run installs the screens into their own Python environment (`/opt/open-erp/setup-venv`,
from `packaging/linux/setup-requirements.txt`, locked by `setup-constraints.txt`) and adds a short
command. After that:

```bash
sudo open-erp-setup              # welcome screen
sudo open-erp-setup install      # straight to the steps
sudo open-erp-setup dashboard    # straight to the meters
```

Everything the setup runs, and its output, is written to `/var/log/open-erp-setup.log`.
Answers typed into a command are never written there.

The window should be at least 80 × 24. Every colour is one of the 256 standard terminal colours,
so the screens look the same over SSH from Windows Terminal.

## Practice run on any computer

`--demo` uses a pretend server that answers like a new Ubuntu server and remembers each step,
so the whole install can be tried without changing anything:

```powershell
.\.venv\Scripts\open-erp-setup --demo
.\.venv\Scripts\open-erp-setup dashboard --demo
```

Quit with `q` (or Ctrl+Q).

## How it fits together

| Module | Job |
| --- | --- |
| `steps.py` | Each step's check (what is done) and plan (the guide's commands still needed) |
| `system.py` | Runs commands and reads files; `RealSystem` on the server |
| `demo.py` | `DemoSystem`, the pretend server for `--demo`, tests and screenshots |
| `facts.py` | Server facts and the dashboard's meter readings |
| `look.py` | Colours, status words (the desktop's Server Health words), meters and graph |
| `app.py` | The screens (Textual) |

The screens only talk to a `System`, so the steps and screens are tested against `DemoSystem`:

```powershell
.\.venv\Scripts\python.exe -m pytest packages\server-setup\tests -q
```
