"""Decides which commands only READ the system and may run without approval.

This is an allow list. Anything not recognised needs approval. Recognised
commands are run directly, without a shell, so there is no expansion,
redirection or chaining to sneak through.
"""
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading

from .runner import Cancel, with_docker_group

SAFE_PATH = "/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/bin:/snap/bin"
# Harmless with any arguments
ANY_ARGS = {"free", "uptime", "df", "du", "lsblk", "lscpu", "lsmem", "lspci", "lsusb", "nproc",
            "whoami", "id", "uname", "pgrep", "pidof", "ls", "stat", "wc", "vmstat", "iostat",
            "mpstat", "who", "w", "last", "groups", "which"}
TEXT_ROOTS = ("/proc/", "/sys/", "/etc/", "/var/log/", "/usr/lib/os-release")
SECRET = re.compile(r"shadow|environ|passwd-|sudoers|private|secret|token|credential|password|"
                    r"\.ssh|\.gnupg|\.env|\.pem|\.key|system-connections|/fd/|kcore|/root/", re.I)


def _flags(args, pattern):
    return all(re.fullmatch(pattern, a) for a in args)


def _text_files(files):
    """Only system text files; personal files need approval."""
    for f in files:
        real = os.path.realpath(os.path.expanduser(f))
        if not real.startswith(TEXT_ROOTS) or SECRET.search(real) or SECRET.search(f):
            return False
    return True


def _text_reader(name, args):
    files, skip, words = [], False, []
    for a in args:
        if skip:
            skip = False
        elif name in ("head", "tail") and a in ("-n", "-c"):
            skip = True
        elif a.startswith("-") and a != "-":
            if name == "grep" and not re.fullmatch(r"-[ivnEFwxco]+", a):
                return False  # no recursive or pattern-file options
            if name == "tail" and not re.fullmatch(r"-(n?\d+|c\d+|q)", a):
                return False  # -f never ends
            if name == "head" and not re.fullmatch(r"-(n?\d+|c\d+|q)", a):
                return False
            if name == "cat" and not re.fullmatch(r"-[AnbsET]+", a):
                return False
        else:
            words.append(a)
    files = words[1:] if name == "grep" else words
    return _text_files(files)


def _systemctl(args):
    rest = [a for a in args if not a.startswith("-")]
    options = [a for a in args if a.startswith("-")]
    ok_options = r"--(no-pager|no-legend|plain|all|failed|full|user|(type|state|property)=[\w,.-]+)|-[alp]|-n\d*"
    if not _flags(options, ok_options):
        return False
    verbs = {"status", "is-active", "is-enabled", "is-failed", "list-units", "list-unit-files",
             "list-timers", "list-sockets", "list-dependencies", "show", "cat"}
    return not rest or rest[0] in verbs


def _journalctl(args):
    takes_value = {"-u", "-n", "-p", "--unit", "--since", "--until", "--lines", "--priority"}
    skip = False
    for a in args:
        if skip:
            if a.startswith("-"):
                return False
            skip = False
        elif a in takes_value:
            skip = True
        elif not re.fullmatch(r"-[krxeqa]+|-(n|b-?)\d*|--(no-pager|reverse|dmesg|disk-usage|boot|"
                              r"list-boots|(unit|since|until|lines|priority)=.+)", a):
            return False
    return not skip


def _find(args):
    with_value = {"-name", "-iname", "-type", "-size", "-mtime", "-mmin", "-maxdepth", "-mindepth",
                  "-user", "-newer", "-printf", "-path", "-regex", "-perm"}
    alone = {"-xdev", "-print", "-empty", "-not", "-o", "-a", "!"}
    seen_expression, skip = False, False
    for a in args:
        if skip:
            skip = False
        elif a in with_value:
            seen_expression, skip = True, True
        elif a in alone:
            seen_expression = True
        elif a.startswith("-") or seen_expression:
            return False  # includes -delete, -exec, -fprint
    return True


def _docker(args):
    if not args:
        return False
    if args[0] == "compose":
        rest = args[1:]
        return rest[:1] in (["ls"], ["ps"], ["version"], ["images"]) and _flags(rest[1:], r"-a|-q|--all")
    if args[0] in ("ps", "images", "version", "info", "--version"):
        return True
    if args[0] in ("container", "image", "volume", "network", "context", "node", "service"):
        return args[1:2] in (["ls"], ["list"])
    if args[:2] == ["system", "df"]:
        return True
    if args[0] == "stats":
        return "--no-stream" in args
    if args[0] == "logs":
        return not any(a.startswith("--follow") or re.fullmatch(r"-\w*f\w*", a) for a in args)
    return False


# Asking a program for its version. Programs run when asked, so this is limited
# to installed ones, and short forms only where they really mean "version".
SYSTEM_DIRS = ("/usr/bin", "/bin", "/usr/sbin", "/sbin", "/snap/bin")
NEVER = {"sudo", "su", "pkexec", "doas", "reboot", "shutdown", "halt", "poweroff", "init", "telinit"}
SHORT_VERSION = {
    "node": "-v", "npm": "-v", "nginx": "-v", "ssh": "-V", "python": "-V", "python3": "-V",
    "java": "-version", "javac": "-version", "go": "version", "kubectl": "version --client",
    "helm": "version", "openssl": "version", "terraform": "version", "snap": "version",
}


def is_version_query(name, args):
    if name in NEVER or "/" in name:
        return False
    if args != ["--version"] and " ".join(args) != SHORT_VERSION.get(name):
        return False
    path = shutil.which(name, path=SAFE_PATH)
    if not path:
        return False
    if os.path.dirname(path) in SYSTEM_DIRS:
        return True
    try:  # elsewhere (e.g. /usr/local/bin) only compiled programs, not ad-hoc scripts
        with open(path, "rb") as f:
            return f.read(4) == b"\x7fELF"
    except OSError:
        return False


def _pip(args):
    return args[:1] == ["list"] and _flags(args[1:], r"--format=(columns|freeze|json)|--user")


def _ip(args):
    words = [a for a in args if not a.startswith("-")]
    if not _flags([a for a in args if a.startswith("-")], r"-(br|brief|4|6|s|c)"):
        return False
    return bool(words) and words[0] in ("a", "addr", "address", "link", "route", "r", "neigh") \
        and (len(words) == 1 or words[1] in ("show", "list"))


RULES = {
    "cat": lambda a: _text_reader("cat", a),
    "grep": lambda a: _text_reader("grep", a),
    "head": lambda a: _text_reader("head", a),
    "tail": lambda a: _text_reader("tail", a),
    # BSD-style "e" prints other processes' environment variables
    "ps": lambda a: not any(not x.startswith("-") and "e" in x and "," not in x and "=" not in x for x in a),
    "top": lambda a: _flags(a, r"-b|-n|1|-bn1|-o|[%+]?(CPU|MEM)") and any(x in ("-b", "-bn1") for x in a),
    "sort": lambda a: _flags(a, r"-[nrhufbMV]+|-k\d+[\d,.nrh]*"),
    "uniq": lambda a: _flags(a, r"-[cdui]+"),
    "date": lambda a: _flags(a, r"\+.*|-u|-R|-I"),
    "hostname": lambda a: _flags(a, r"-[Iifsd]"),
    "sensors": lambda a: _flags(a, r"-[Af]"),
    "ss": lambda a: _flags(a, r"-[tulpnaxs46Hemoir]+"),
    "ip": _ip,
    "systemctl": _systemctl,
    "journalctl": _journalctl,
    "find": _find,
    "docker": _docker,
    "pip": _pip,
    "crontab": lambda a: a == ["-l"],
    "pip3": _pip,
    "npm": lambda a: a[:1] in (["ls"], ["list"]) and _flags(a[1:], r"-g|--global|--depth=\d+"),
    "dpkg": lambda a: bool(a) and a[0] in ("-l", "-L", "-s", "-S", "--list", "--status")
            and not any(x.startswith("-") for x in a[1:]),
    "apt": lambda a: bool(a) and a[0] in ("list", "show", "policy") and _flags(a[1:], r"--installed|--upgradable|[\w.+:*-]+"),
    "apt-cache": lambda a: bool(a) and a[0] in ("show", "policy", "depends", "rdepends", "search")
                 and not any(x.startswith("-") for x in a),
    "snap": lambda a: a[:1] in (["list"], ["version"]),
    "flatpak": lambda a: a[:1] == ["list"],
    "ollama": lambda a: a in (["list"], ["ps"]),
    "nvidia-smi": lambda a: _flags(a, r"--query-gpu=[\w.,]+|--format=[\w,]+|-L"),
}


def parse(command):
    """Return a list of argv lists (a pipeline) if read-only, else None."""
    # output is captured anyway, so these common redirections add nothing
    command = re.sub(r"\s+2>(/dev/null|&1)(?=\s|$)", "", command)
    if not command.isprintable() or re.search(r"[`$\\]", command):
        return None
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        tokens = list(lex)
    except ValueError:
        return None
    # Shell features other than a plain pipe need approval. Globs do too,
    # because commands here run without a shell to expand them.
    stages = [[]]
    for t in tokens:
        if t == "|":
            stages.append([])
        elif set(t) <= set("();<>|&"):
            return None
        else:
            stages[-1].append(t)
    for argv in stages:
        if not argv or len(stages) > 4:
            return None
        name, args = argv[0], argv[1:]
        if not (name in ANY_ARGS or (name in RULES and RULES[name](args))
                or is_version_query(name, args)):
            return None
        # --files0-from makes du and wc print the contents of any file
        if any(a.startswith("--files") for a in args):
            return None
        # no shell here, so wildcards would not expand
        if name not in ("find", "grep", "apt", "apt-cache") and any(set("*?[") & set(a) for a in args):
            return None
        argv[1:] = [os.path.expanduser(a) for a in args]
    return stages


def run_pipeline(stages, cancel=None, timeout=60, limit=8000):
    """Run argv lists connected by pipes, without a shell. Returns (code, output)."""
    cancel = cancel or Cancel()
    cancel.check()
    env = {**os.environ, "PATH": SAFE_PATH, "PAGER": "cat", "SYSTEMD_PAGER": "cat"}
    procs, read_end, write_end = [], *os.pipe()
    stdin = subprocess.DEVNULL
    try:
        for i, argv in enumerate(stages):
            last = i == len(stages) - 1
            try:
                p = subprocess.Popen(with_docker_group(argv), stdin=stdin, env=env, start_new_session=True,
                                     stdout=write_end if last else subprocess.PIPE,
                                     stderr=write_end)
            except OSError as e:
                os.close(read_end)
                return 127, f"{argv[0]}: {e.strerror}"
            if procs:
                procs[-1].stdout.close()
            procs.append(p)
            stdin = p.stdout
    finally:
        os.close(write_end)
        if len(procs) < len(stages):
            for p in procs:
                p.kill()
                p.wait()

    def kill():
        for p in procs:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass

    timer = threading.Timer(timeout, kill)
    timer.start()
    unregister = cancel.on_cancel(kill)
    data = bytearray()
    try:
        with os.fdopen(read_end, "rb") as out:
            while chunk := out.read1(65536):
                data += chunk[:limit - len(data)]
        for p in procs:
            p.wait()
    finally:
        timer.cancel()
        unregister()
    cancel.check()
    return procs[-1].returncode, data.decode(errors="replace").strip()
