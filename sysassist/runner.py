"""Cancellation and subprocess running, shared by the Stop button and all tools."""
import grp
import os
import pwd
import re
import shlex
import shutil
import signal
import subprocess
import threading


class Cancelled(Exception):
    pass


class Cancel:
    """One per question. set() stops whatever is currently running."""

    def __init__(self):
        self.event = threading.Event()
        self._lock = threading.Lock()
        self._hooks = []

    def set(self):
        with self._lock:
            self.event.set()
            hooks, self._hooks = self._hooks, []
        for hook in hooks:
            hook()

    def on_cancel(self, hook):
        """Register a way to interrupt the current step. Returns an 'unregister'."""
        with self._lock:
            if not self.event.is_set():
                self._hooks.append(hook)
                return lambda: self._drop(hook)
        hook()
        return lambda: None

    def _drop(self, hook):
        with self._lock:
            if hook in self._hooks:
                self._hooks.remove(hook)

    def check(self):
        if self.event.is_set():
            raise Cancelled


def docker_group_state():
    """'ok', 'stale' (member, but this login session predates it) or 'not member'."""
    try:
        group = grp.getgrnam("docker")
        user = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return "not member"
    if group.gr_gid in os.getgroups() or os.getuid() == 0:
        return "ok"
    return "stale" if user in group.gr_mem else "not member"


def with_docker_group(cmd):
    """Run docker through 'sg' when you joined the group after logging in.

    This grants nothing new: sg only works without a password for members.
    """
    uses_docker = cmd[:1] == ["docker"] or (
        cmd[:2] == ["bash", "-c"] and re.search(r"\bdocker\b", cmd[2]))
    if uses_docker and docker_group_state() == "stale" and shutil.which("sg"):
        return ["sg", "docker", "-c", shlex.join(cmd)]
    return cmd


def run(cmd, cancel=None, timeout=60, limit=20000, errors_too=True):
    """Run cmd. Returns (exit_code, output). Output beyond `limit` is discarded."""
    cancel = cancel or Cancel()
    cancel.check()
    try:
        p = subprocess.Popen(with_docker_group(cmd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT if errors_too else subprocess.DEVNULL,
                             start_new_session=True)
    except OSError as e:
        return 127, str(e)
    timed_out = threading.Event()

    def kill():
        try:
            os.killpg(p.pid, signal.SIGKILL)  # the whole group, including children
        except OSError:
            pass

    def expire():
        timed_out.set()
        kill()

    timer = threading.Timer(timeout, expire)
    timer.start()
    unregister = cancel.on_cancel(kill)
    data, cut = bytearray(), False
    try:
        while chunk := p.stdout.read1(65536):
            room = limit - len(data)
            data += chunk[:room]
            cut = cut or len(chunk) > room
        p.wait()
    finally:
        timer.cancel()
        unregister()
        p.stdout.close()
    cancel.check()
    text = data.decode(errors="replace").strip()
    if cut:
        text += "\n[output shortened]"
    if timed_out.is_set():
        text += f"\n[stopped after {timeout} seconds]"
    return p.returncode, text
