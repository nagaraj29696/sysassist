# System Assistant

Chat-driven task manager for Ubuntu 24.04+, using a local Ollama model.

## Install
    sudo apt install ./sysassist.deb
Then open "System Assistant" from the app launcher, or run `sysassist`.
Ollama must be running with at least one model that supports tools.
Pick the model from the list at the top left. Stop an answer with Stop or Esc.

## Approval
Read-only commands (free, df, ps, systemctl status, journalctl, docker ps ...) run at once.
Anything else waits for you. The list is in sysassist/readonly.py. The switch at the
bottom left turns automatic running off.

## Administrator commands
A command with `sudo` opens Ubuntu's password window (pkexec) after you approve it.
The app never sees the password. Commands that ask questions (adduser, passwd,
apt install without -y) are typed into the Terminal page; you press Enter.

## Background history and alerts
Off until you switch it on in the History page. It runs as your user service
`sysassist-monitor`, samples every 30 seconds and keeps 7 days.
    systemctl --user status sysassist-monitor

## Cloud models (optional)
Click the key button at the top to add a Gemini or Claude API key. Cloud models then
appear in the model list with a cloud mark. The app asks before sending anything to a
provider the first time. Recognisable passwords and keys are hidden, on a best-effort
basis. Keys are kept in the Ubuntu keyring (or ~/.config/sysassist/keys.json, readable
only by you, if there is no keyring).

## Data on disk (readable only by you)
    ~/.config/sysassist/settings.json
    ~/.local/share/sysassist/queries.jsonl   query logs, including command output
    ~/.local/share/sysassist/history.db      only if background recording is on
    ~/.local/share/sysassist/chat.json       only if "Keep memory after closing" is on

## Run from source
    sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-vte-3.91 pkexec libnotify-bin gir1.2-secret-1 python3-psutil
    /usr/bin/python3 -m sysassist
    AGENT_MODEL=qwen2.5:7b /usr/bin/python3 -m sysassist   # another model

## Files
    sysassist/app.py      window and widgets
    sysassist/style.css   colours and styling
    sysassist/agent.py    model loop, Ollama and tools
    sysassist/cloud.py    Gemini and Claude
    sysassist/keys.py     API key storage
    sysassist/net.py      stoppable HTTP
    sysassist/actions.py  safety gate (all changes pass through here)
    sysassist/system.py   read-only system information
    sysassist/storage.py  disk usage by apps, files and caches
    sysassist/runner.py   Stop button and command running
    sysassist/readonly.py which commands run without approval
    sysassist/docker.py   Docker information
    sysassist/views.py    Dashboard, Docker, Storage, Memory, Logs pages
    sysassist/charts.py   graphs
    sysassist/store.py    saved memory and logs
    sysassist/settings.py preferences
    sysassist/widgets.py  shared UI helpers

## Test
    /usr/bin/python3 -m unittest discover -s tests

## Not included yet
A top-bar icon, and enabling disabled services from the list (ask in chat).
