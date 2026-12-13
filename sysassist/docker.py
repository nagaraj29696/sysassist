"""Read-only Docker information."""
import json
import re

from .runner import docker_group_state, run

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,200}$")
def why_refused(output):
    """Explain a 'permission denied' from Docker."""
    state = docker_group_state()
    if state == "not member":
        fix = ("Your user is not in the docker group (if docker works in your terminal, you are "
               "probably using sudo there). To allow it: sudo usermod -aG docker $USER, then "
               "reboot. Members of that group effectively have root access.")
    elif state == "stale":
        fix = "You are in the docker group, but this login is older than that. Reboot, then retry."
    else:
        fix = ("Your user has the docker group, so the app may be reaching a different Docker. "
               "Compare 'docker context ls' and 'echo $DOCKER_HOST' in your terminal.")
    return f"Docker refused access. {fix}\nDocker said: {output.strip()[:200]}"


def _docker(args, cancel=None, timeout=30):
    code, out = run(["docker", *args], cancel, timeout=timeout, limit=200000)
    if code == 127:
        raise RuntimeError("Docker is not installed.")
    if code and "permission denied" in out.lower():
        raise RuntimeError(why_refused(out))
    if code:
        raise RuntimeError(out[:500] or "docker failed")
    return out


def _json_lines(args, cancel=None):
    rows = []
    for line in _docker([*args, "--format", "{{json .}}"], cancel).splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    return rows


def containers(cancel=None):
    return _json_lines(["ps", "-a"], cancel)


def projects(cancel=None):
    """Compose projects as [{'Name':..., 'Status':...}]. Empty if compose is missing."""
    try:
        return json.loads(_docker(["compose", "ls", "-a", "--format", "json"], cancel) or "[]")
    except (RuntimeError, ValueError):
        return []


def images(cancel=None):
    return _json_lines(["images"], cancel)


def logs(name, cancel=None):
    if not NAME_RE.match(name):
        return "Give a valid container name."
    return _docker(["logs", "--tail", "60", name], cancel)[-6000:] or "(no log output)"


def report(what="containers", name="", cancel=None):
    commands = {"containers": ["ps", "-a"], "images": ["images"], "volumes": ["volume", "ls"],
                "networks": ["network", "ls"], "stats": ["stats", "--no-stream"],
                "disk": ["system", "df"], "compose": ["compose", "ls", "-a"],
                "version": ["version"]}
    try:
        if what == "logs":
            return logs(name, cancel)
        return _docker(commands.get(what, commands["containers"]), cancel)[:7000]
    except RuntimeError as e:
        return str(e)
