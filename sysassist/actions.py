"""Safety gate. Every change to the system goes through this file.

The model and the UI can only *propose* an Action. Nothing happens until the
user confirms it and execute() is called.
"""
import os
import re
import shlex
from dataclasses import dataclass

import psutil

from . import docker, readonly
from .runner import Cancelled, run

PROTECTED_PROCESSES = (
    "systemd", "init", "kthreadd", "dbus-", "gdm", "gnome-shell", "gnome-session",
    "Xorg", "Xwayland", "sshd", "polkitd", "NetworkManager", "dockerd",
    "containerd", "ollama",
)
PROTECTED_SERVICES = (
    "systemd-", "user@", "ssh.", "sshd.", "gdm", "display-manager", "dbus",
    "polkit", "NetworkManager", "ollama",
)
SERVICE_VERBS = ("start", "stop", "restart", "enable", "disable")
DOCKER_VERBS = ("start", "stop", "restart", "pause", "unpause", "remove", "remove-image", "prune",
                "compose-start", "compose-stop", "compose-restart", "compose-down")
UNIT_RE = re.compile(r"^[A-Za-z0-9_@][A-Za-z0-9_.@:\\-]*\.service$")


class Refused(Exception):
    """The request is not allowed. The message is shown to the user."""


@dataclass
class Action:
    kind: str            # "process", "service" or "command"
    title: str
    detail: str
    risk: str            # "change" or "destructive"
    verb: str = ""
    target: str = ""
    pid: int = 0
    started: float = 0.0  # process start time, guards against PID reuse
    confirm_word: str = ""  # destructive actions need this typed


def _own_family():
    """PIDs of this app and every parent of it."""
    me = psutil.Process()
    return {me.pid, *(p.pid for p in me.parents())}


def process_action(pid: int, force: bool = False) -> Action:
    try:
        p = psutil.Process(int(pid))
        name, started = p.name(), p.create_time()
        user, mem = p.username(), p.memory_info().rss
    except (psutil.Error, ValueError, OverflowError):
        raise Refused(f"No accessible process with PID {pid}.")
    if p.pid <= 2 or p.pid in _own_family() or name.startswith(PROTECTED_PROCESSES):
        raise Refused(f"'{name}' (PID {p.pid}) is protected. Stopping it could break your session.")
    verb = "force kill" if force else "stop"
    return Action(
        kind="process", verb=verb, pid=p.pid, started=started, target=name,
        title=f"{'Force kill' if force else 'Stop'} {name}?",
        detail=f"PID {p.pid} · user {user} · {mem / 1024**2:.0f} MB of RAM"
               + ("\nUnsaved work in this process will be lost." if force else ""),
        risk="destructive" if force else "change",
        confirm_word=name if force else "",
    )


def service_action(verb: str, name: str) -> Action:
    verb, name = str(verb).lower().strip(), str(name).strip()
    if verb not in SERVICE_VERBS:
        raise Refused(f"Unsupported service action: {verb}")
    if not name.endswith(".service"):
        name += ".service"
    if not UNIT_RE.match(name):
        raise Refused(f"Not a valid service name: {name!r}")
    if verb in ("stop", "restart", "disable") and name.startswith(PROTECTED_SERVICES):
        raise Refused(f"{name} is protected. You can manage it in a terminal if you really need to.")
    risk = "destructive" if verb == "disable" else "change"
    return Action(
        kind="service", verb=verb, target=name, risk=risk,
        title=f"{verb.capitalize()} {name}?",
        detail=f"Runs: systemctl {verb} {name}\nUbuntu may ask for your password.",
        confirm_word=name.removesuffix(".service") if risk == "destructive" else "",
    )


def docker_action(verb: str, name: str = "") -> Action:
    verb, name = str(verb).lower().strip(), str(name).strip()
    if verb not in DOCKER_VERBS:
        raise Refused(f"Unsupported Docker action: {verb}")
    if verb == "prune":
        return Action(
            kind="docker", verb=verb, risk="destructive", confirm_word="prune",
            title="Clean up unused Docker data?",
            detail="Runs: docker system prune -f\nRemoves ALL stopped containers, unused "
                   "networks, dangling images and build cache. Volumes are kept.")
    if not docker.NAME_RE.match(name):
        raise Refused(f"Not a valid container or image name: {name!r}")
    if verb.startswith("compose-"):
        step = verb.split("-")[1]
        down = step == "down"
        return Action(
            kind="docker", verb=verb, target=name, risk="destructive" if down else "change",
            confirm_word=name if down else "", title=f"{step.capitalize()} project {name}?",
            detail=f"Runs: docker compose -p {name} {step}"
                   + ("\nRemoves the project's containers and networks. Volumes are kept." if down else ""))
    removing = verb.startswith("remove")
    argv = {"remove": "rm", "remove-image": "rmi"}.get(verb, verb)
    what = "image" if verb == "remove-image" else "container"
    return Action(
        kind="docker", verb=verb, target=name, risk="destructive" if removing else "change",
        confirm_word=name if removing else "",
        title=f"{'Remove' if removing else verb.capitalize()} {what} {name}?",
        detail=f"Runs: docker {argv} {name}" + ("\nThis cannot be undone." if removing else ""))


def command_action(command: str) -> Action:
    command = str(command).strip()
    # isprintable() rejects newlines and hidden direction-override characters
    if not command or len(command) > 500 or not command.isprintable():
        raise Refused("Command is empty, too long, or contains hidden characters.")
    if readonly.parse(command):
        return Action(kind="command", target=command, risk="read", title="Run this command?",
                      detail=f"$ {command}\n\nThis only reads information.")
    if needs_terminal(command):
        return Action(
            kind="command", target=command, risk="terminal", title="Run this in the Terminal",
            detail=f"$ {command}\n\nIt may ask you questions or a password, so it runs in the "
                   "Terminal page. You press Enter there.")
    if SUDO.search(command):
        return Action(
            kind="command", target=command, risk="root", confirm_word="run",
            title="Run as administrator?",
            detail=f"$ {command}\n\nUbuntu will ask for your password. The WHOLE line runs as "
                   "administrator and can change anything. Read it first.")
    return Action(
        kind="command", target=command, risk="destructive", confirm_word="run",
        title="Run this command?",
        detail=f"$ {command}\n\nThe safety list does not cover custom commands. Read it first.",
    )


SUDO = re.compile(r"(^|[;&|(]\s*)sudo\s+")
ASKS_QUESTIONS = {"adduser", "passwd", "visudo", "nano", "vim", "vi", "less", "more", "top",
                  "htop", "ssh", "su", "mysql", "psql", "login", "chfn", "chsh", "doas", "pkexec"}


def needs_terminal(command):
    """True for commands that cannot work without someone typing into them."""
    for part in re.split(r"[;&|()]+", command):
        words = part.split()
        if words[:1] == ["sudo"]:
            words = words[1:]
            if words and words[0].startswith("-"):
                return True  # sudo options such as -u or -i
        if not words:
            continue
        if words[0] in ASKS_QUESTIONS:
            return True
        if words[0] in ("apt", "apt-get") and {"install", "remove", "purge", "upgrade",
                                               "full-upgrade", "autoremove"} & set(words) \
                and not {"-y", "--yes"} & set(words):
            return True
    return False


def as_root(command):
    """The pkexec argv for an approved 'sudo ...' line."""
    inner = SUDO.sub(r"\1", command)
    # pkexec switches to root's home, so "~" has to keep meaning yours
    home = shlex.quote(os.path.expanduser("~"))
    inner = re.sub(r"(?<![\w/'\"])~(?=/|\s|$)", lambda _m: home, inner)
    return ["pkexec", "bash", "-c", inner]


def execute(a: Action, cancel=None):
    """Carry out a confirmed action. Returns (success, message)."""
    try:
        if a.kind == "process":
            p = psutil.Process(a.pid)
            if p.create_time() != a.started:
                return False, "That process already exited and its PID was reused. Nothing done."
            p.kill() if a.verb == "force kill" else p.terminate()
            try:
                p.wait(timeout=3)
            except psutil.TimeoutExpired:
                return False, f"{a.target} is still running. Try 'Force kill'."
            return True, f"{a.target} (PID {a.pid}) stopped."
        stages = readonly.parse(a.target) if a.kind == "command" and a.risk == "read" else None
        if stages:  # no shell for commands that run without approval
            code, out = readonly.run_pipeline(stages, cancel)
        else:
            if a.kind == "service":
                cmd = ["systemctl", a.verb, a.target]
            elif a.kind == "docker":
                argv = {"remove": ["rm"], "remove-image": ["rmi"],
                        "prune": ["system", "prune", "-f"]}.get(a.verb, [a.verb])
                cmd = ["docker", *argv, *([a.target] if a.target else [])]
                if a.verb.startswith("compose-"):
                    cmd = ["docker", "compose", "-p", a.target, a.verb.split("-")[1]]
            elif a.risk == "root":
                cmd = as_root(a.target)
            elif a.risk == "terminal":
                return False, "This command has to be run in the Terminal page."
            else:
                cmd = ["bash", "-c", a.target]
            code, out = run(cmd, cancel, timeout=900 if a.risk == "root" else 120, limit=8000)
            if a.risk == "root" and code in (126, 127) and "Not authorized" in out or \
                    a.risk == "root" and code == 126:
                return False, "The password window was closed or the password was not accepted."
        if code:
            return False, f"Exit code {code}\n{out}".strip()
        return True, out or "Done (no output)."
    except Cancelled:
        return False, "Stopped by you. A service change already sent to systemd may still finish."
    except psutil.NoSuchProcess:
        return True, f"{a.target} had already exited."
    except psutil.AccessDenied:
        # another user's process: let Ubuntu ask for the password
        signal_name = "-KILL" if a.verb == "force kill" else "-TERM"
        code, out = run(["pkexec", "kill", signal_name, str(a.pid)], cancel, timeout=300)
        return (True, f"{a.target} (PID {a.pid}) was signalled.") if code == 0 else \
            (False, out or "Permission was not given.")
    except OSError as e:
        return False, str(e)
