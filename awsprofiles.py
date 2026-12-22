#!/usr/bin/env python3
"""AWS profile tool: create profiles from IAM Identity Center (IDC) and browse them.

  python awsprofiles.py                  menu
  python awsprofiles.py add              create / sync profiles from an IDC
  python awsprofiles.py list [text]      show profiles in groups
  python awsprofiles.py explore          interactive explorer
  python awsprofiles.py renew [session]  renew SSO tokens, using the browser only when needed
  python awsprofiles.py edit NAME        change a profile's name or region
  python awsprofiles.py delete NAME      delete a profile, or a whole IDC with --group
  python awsprofiles.py backup [PLACE]   save the AWS config to one zip file
  python awsprofiles.py restore [FILE]   bring it back, for example on a new computer
  python awsprofiles.py install          set up the short command: awstool

In the menu and explorer: Up/Down, PgUp/PgDn, Home/End to move, Enter or Right to
open, Left or Esc to go back, / to search, s to sync an IDC, r to renew its
token, c to copy a profile name, e to edit, d to delete, q to quit.

Works on Windows, Linux and macOS. Needs Python 3.8+ and AWS CLI v2 (for login
and checks); no pip packages. The config file is backed up before every change.
"""
import argparse
import base64
import configparser
import contextlib
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from collections import Counter, OrderedDict, namedtuple
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import msvcrt
except ImportError:  # Linux and macOS
    msvcrt = None
    import select as io_select
    import termios
    import tty

DEFAULT_REGION = "ap-southeast-5"  # Malaysia
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
REGION_RE = re.compile(r"^[a-z]{2,4}(-[a-z]+)+-\d$")
COMMAND = "awstool"
ROLE_RE = re.compile(r"^[\w+=,.@-]+$", re.ASCII)

# Used only when the AWS CLI's own region list cannot be found.
REGIONS = """\
af-south-1 Africa (Cape Town)
ap-east-1 Asia Pacific (Hong Kong)
ap-east-2 Asia Pacific (Taipei)
ap-northeast-1 Asia Pacific (Tokyo)
ap-northeast-2 Asia Pacific (Seoul)
ap-northeast-3 Asia Pacific (Osaka)
ap-south-1 Asia Pacific (Mumbai)
ap-south-2 Asia Pacific (Hyderabad)
ap-southeast-1 Asia Pacific (Singapore)
ap-southeast-2 Asia Pacific (Sydney)
ap-southeast-3 Asia Pacific (Jakarta)
ap-southeast-4 Asia Pacific (Melbourne)
ap-southeast-5 Asia Pacific (Malaysia)
ap-southeast-6 Asia Pacific (New Zealand)
ap-southeast-7 Asia Pacific (Thailand)
ca-central-1 Canada (Central)
ca-west-1 Canada West (Calgary)
eu-central-1 Europe (Frankfurt)
eu-central-2 Europe (Zurich)
eu-north-1 Europe (Stockholm)
eu-south-1 Europe (Milan)
eu-south-2 Europe (Spain)
eu-west-1 Europe (Ireland)
eu-west-2 Europe (London)
eu-west-3 Europe (Paris)
il-central-1 Israel (Tel Aviv)
me-central-1 Middle East (UAE)
me-south-1 Middle East (Bahrain)
mx-central-1 Mexico (Central)
sa-east-1 South America (Sao Paulo)
us-east-1 US East (N. Virginia)
us-east-2 US East (Ohio)
us-west-1 US West (N. California)
us-west-2 US West (Oregon)
"""

Profile = namedtuple("Profile", "name kind group url account role region")
Session = namedtuple("Session", "name url region")
Planned = namedtuple("Planned", "name account account_name role")


class ToolError(Exception):
    """A problem to show to the user without a traceback."""


class Cancelled(ToolError):
    """The user cancelled a question or a login."""

    def __init__(self):
        super().__init__("Cancelled.")


class Quit(Exception):
    """The user pressed q."""


# ---------- terminal ----------

USE_COLOR = False


def setup_terminal():
    global USE_COLOR
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    USE_COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ
    if os.name == "nt" and sys.stdout.isatty():
        os.system("")  # turns on ANSI codes in the Windows console


def paint(text, code):
    return "\033[%sm%s\033[0m" % (code, text) if USE_COLOR else text


def bold(t): return paint(t, "1")
def dim(t): return paint(t, "2")
def green(t): return paint(t, "32")
def yellow(t): return paint(t, "33")
def red(t): return paint(t, "31")
def cyan(t): return paint(t, "36")


ANSI = re.compile(r"\033\[[0-9;?]*[A-Za-z]")


def char_width(ch):
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


def text_width(text):
    return sum(map(char_width, ANSI.sub("", text)))


def clip(text, width):
    """Cut text to a screen width, keeping colour codes intact."""
    if text_width(text) <= width:
        return text
    out, used, i = [], 0, 0
    while i < len(text):
        code = ANSI.match(text, i)
        if code:
            out.append(code.group())
            i = code.end()
            continue
        if used + char_width(text[i]) > width - 1:
            break
        out.append(text[i])
        used += char_width(text[i])
        i += 1
    return "".join(out) + "\u2026" + ("\033[0m" if ANSI.search(text) else "")


def tint(text):
    """Colour a status text by how it starts."""
    for start, colour in (("OK", green), ("logged in", green), ("expired", yellow), ("not logged in", red),
                          ("FAILED", red), ("same as", yellow), ("duplicate", yellow), ("no region", yellow),
                          ("sso-session missing", red)):
        if text.lstrip().startswith(start):
            return colour(text)
    return text


def table_lines(headers, rows, width=None, selected=None, visible=None):
    """Draw a boxed table as lines. selected is a row index; visible is a range of rows to draw."""
    rows = [[str(c) for c in row] for row in rows]
    full = ([list(headers)] if headers else []) + rows
    widths = [max(text_width(row[i]) for row in full) for i in range(len(full[0]))]
    gutter = 2 if selected is not None else 0
    if width:  # shrink from the right; the first column goes last and account IDs stay whole
        over = gutter + sum(widths) + 3 * len(widths) + 1 - width
        for i in list(range(len(widths) - 1, 0, -1)) + [0]:
            if over > 0 and not (headers and headers[i] == "ACCOUNT ID"):
                cut = max(0, min(over, widths[i] - 10))
                widths[i] -= cut
                over -= cut
    pad = " " * gutter
    bar = dim("\u2502")

    def rule(left, mid, right):
        return pad + dim(left + mid.join("\u2500" * (w + 2) for w in widths) + right)

    def cells(row):
        for text, w in zip(row, widths):
            text = clip(text, w)
            yield " " + text + " " * (w - text_width(text)) + " "
    lines = [rule("\u250c", "\u252c", "\u2510")]
    if headers:
        lines += [pad + bar + bar.join(bold(c) for c in cells(headers)) + bar, rule("\u251c", "\u253c", "\u2524")]
    for i in visible if visible is not None else range(len(rows)):
        if i == selected:
            lines.append(cyan("\u25b6 ") + bar + paint("\u2502".join(cells(rows[i])), "7") + bar)
        else:
            lines.append(pad + bar + bar.join(tint(c) for c in cells(rows[i])) + bar)
    lines.append(rule("\u2514", "\u2534", "\u2518"))
    return lines


def table(headers, rows):
    width = shutil.get_terminal_size().columns if sys.stdout.isatty() else None
    print("\n".join(table_lines(headers, rows, width)))


# ---------- full-screen lists ----------

def interactive():
    return sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get("TERM") != "dumb"


class FullScreen:
    """Full-screen mode for 'with'. It uses the alternate screen, so earlier terminal output is kept."""

    def __init__(self):
        self.on = False
        self.stack = []
        self.saved = None

    def _start(self):
        if not msvcrt:
            self.saved = termios.tcgetattr(sys.stdin.fileno())
            tty.setcbreak(sys.stdin.fileno())
        sys.stdout.write("\033[?1049h\033[?25l")
        sys.stdout.flush()
        self.on = True

    def _stop(self):
        sys.stdout.write("\033[?25h\033[?1049l")
        sys.stdout.flush()
        if self.saved:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self.saved)
            self.saved = None
        self.on = False

    def __enter__(self):
        self.stack.append(not self.on and interactive())
        if self.stack[-1]:
            self._start()
        return self

    def __exit__(self, *_exc):
        if self.stack.pop() and self.on:
            self._stop()

    @contextlib.contextmanager
    def suspended(self):
        """Go back to the normal screen for prompts and other programs."""
        was_on = self.on
        if was_on:
            self._stop()
        try:
            yield
        finally:
            if was_on:
                self._start()

    def notice(self, text):
        """Show a short 'please wait' text."""
        sys.stdout.write(("\033[H\033[2J\n  " if self.on else "\n") + text + "\n")
        sys.stdout.flush()


SCREEN = FullScreen()
WINDOWS_KEYS = {"H": "up", "P": "down", "K": "left", "M": "right", "I": "pgup", "Q": "pgdn", "G": "home", "O": "end"}
UNIX_KEYS = {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end",
             "1~": "home", "7~": "home", "4~": "end", "8~": "end", "5~": "pgup", "6~": "pgdn"}
PLAIN_KEYS = {"\r": "enter", "\n": "enter", "\x1b": "esc", "\x08": "backspace", "\x7f": "backspace"}


def decode_unix_key(read, more):
    """Turn terminal bytes into a key name. read() gives one byte; more() says if another is waiting."""
    first = read()
    if not first:
        raise EOFError
    if first == b"\x1b" and more():
        intro, seq = read(), ""
        if intro not in (b"[", b"O"):
            return ""
        while len(seq) < 8:
            seq += read().decode("latin-1")
            if not seq or seq[-1].isalpha() or seq[-1] == "~":
                break
        return UNIX_KEYS.get(seq, "")
    extra = 3 if first[0] >= 0xF0 else 2 if first[0] >= 0xE0 else 1 if first[0] >= 0xC0 else 0
    char = (first + b"".join(read() for _ in range(extra))).decode("utf-8", "ignore")
    return PLAIN_KEYS.get(char, char)


def read_key():
    """Wait for one key. Returns a name such as 'up' or 'enter', or the character typed."""
    if msvcrt:
        char = msvcrt.getwch()
        if char in ("\x00", "\xe0"):
            return WINDOWS_KEYS.get(msvcrt.getwch(), "")
        if char == "\x03":
            raise KeyboardInterrupt
        return PLAIN_KEYS.get(char, char)
    fd = sys.stdin.fileno()
    return decode_unix_key(lambda: os.read(fd, 1), lambda: bool(io_select.select([fd], [], [], 0.05)[0]))


def read_line(prompt, initial=""):
    """Like input(), but Esc raises Cancelled. Long text scrolls sideways on one line."""
    if not interactive():
        return input(prompt) or initial
    lead = prompt[:len(prompt) - len(prompt.lstrip("\n"))]
    prompt, text = prompt[len(lead):], initial
    sys.stdout.write(lead + "\033[?25h")
    saved = None if msvcrt else termios.tcgetattr(sys.stdin.fileno())
    try:
        if saved:
            tty.setcbreak(sys.stdin.fileno())
        while True:
            room = max(10, shutil.get_terminal_size().columns - text_width(prompt) - 2)
            tail = text
            while text_width(tail) > room:
                tail = tail[1:]
            sys.stdout.write("\r" + prompt + tail + "\033[K")
            sys.stdout.flush()
            key = read_key()
            if key == "enter":
                return text
            if key == "esc":
                raise Cancelled
            if key == "backspace":
                text = text[:-1]
            elif key == "\x15":  # Ctrl+U
                text = ""
            elif len(key) == 1 and key.isprintable():
                text += key
    finally:
        if saved:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, saved)
        sys.stdout.write("\n" + ("\033[?25l" if SCREEN.on else ""))
        sys.stdout.flush()


def new_state(typing=False, complete=False):
    """List position and search text. complete makes typing work like auto-complete on the first column."""
    return {"row": 0, "top": 0, "query": "", "typing": typing or complete, "complete": complete}


def drop_columns(headers, rows, width):
    """On a narrow screen, leave out columns that the detail page also shows, so names stay whole."""
    for name in ("REGION", "PERMISSION"):
        natural = sum(max(text_width(str(row[i])) for row in [headers] + rows) + 3 for i in range(len(headers))) + 3
        if natural > width and name in headers:
            at = headers.index(name)
            headers = headers[:at] + headers[at + 1:]
            rows = [row[:at] + row[at + 1:] for row in rows]
    return headers, rows


def draw_list(title, headers, rows, shown, keys, message, state):
    size = shutil.get_terminal_size()
    width = size.columns - 1
    if headers and rows:
        headers, rows = drop_columns(headers, rows, width)
    head = title.split("\n")
    foot = [message] if message else []
    if state["typing"] or state["query"]:
        foot.append("Search: %s%s" % (state["query"], "_" if state["typing"] else ""))
    hints = ["\u2191\u2193 move", "Enter select", "Esc back"] + ["%s %s" % kv for kv in keys.items()]
    if headers and "/" not in keys:
        hints.append("/ search")
    if state["typing"]:
        hints = ["type to search", "\u2191\u2193 move", "Enter select",
                 "Esc back" if state["complete"] and not state["query"] else "Esc clear"]
    else:
        hints.append("q quit")
    hint_lines = [""]
    for hint in hints:
        if hint_lines[-1] and text_width(hint_lines[-1] + hint) + 2 > width:
            hint_lines.append("")
        hint_lines[-1] += ("  " if hint_lines[-1] else "") + hint
    foot += [dim(line) for line in hint_lines]
    room = max(1, size.lines - 1 - len(head) - len(foot) - (6 if headers else 4))
    pos = shown.index(state["row"]) if shown else 0
    state["top"] = max(0, min(max(min(state["top"], pos), pos - room + 1), len(shown) - room))
    window = shown[state["top"]:state["top"] + room]
    lines = head + [""]
    if shown:
        lines += table_lines(headers, rows, width, state["row"], window)
        if len(shown) > room:
            foot.insert(0, dim("%d of %d" % (pos + 1, len(shown))))
    else:
        lines.append(yellow("  Nothing found." if state["query"] else "  Nothing here."))
    lines = (lines + [""] + foot)[:size.lines]
    sys.stdout.write("\033[H" + "\n".join(clip(line, width) + "\033[K" for line in lines) + "\033[J")
    sys.stdout.flush()


def pick(title, headers, rows, keys=None, message="", state=None):
    """Let the user choose a row. Returns (action, row index): 'open', 'back', or a key from keys.

    state (from new_state) keeps the position and search text between calls.
    Without a real terminal it falls back to typing a number.
    """
    keys, state = keys or {}, state if state is not None else new_state()
    while True:
        query = state["query"].lower()
        shown = [i for i, row in enumerate(rows) if query in " ".join(map(str, row)).lower()]
        if state["complete"]:
            shown = [i for i, row in enumerate(rows) if row[0].lower().startswith(query)] or shown
        if state["row"] not in shown:
            state["row"] = shown[0] if shown else 0
        if not SCREEN.on:
            action = pick_by_number(title, headers, rows, shown, keys, message, state)
            if action:
                return action
            message = ""
            continue
        draw_list(title, headers, rows, shown, keys, message, state)
        key = read_key()
        if state["typing"]:
            if key == "esc":
                if state["complete"] and not state["query"]:
                    return "back", -1
                state.update(typing=state["complete"], query="")
                continue
            if key == "backspace":
                state["query"] = state["query"][:-1]
                continue
            if len(key) == 1 and key.isprintable():
                state["query"] += key
                continue
        pos = shown.index(state["row"]) if shown else 0
        page = max(1, shutil.get_terminal_size().lines - 10)
        moves = {"up": pos - 1, "down": pos + 1, "home": 0, "end": len(shown) - 1,
                 "pgup": max(0, pos - page), "pgdn": min(len(shown) - 1, pos + page)}
        if key in moves:
            if shown:
                state["row"] = shown[moves[key] % len(shown)]
        elif key in ("enter", "right"):
            if shown:
                state["typing"] = False
                return "open", state["row"]
        elif key == "esc" and state["query"]:
            state["query"] = ""
        elif key in ("esc", "left", "backspace"):
            return "back", -1
        elif key.lower() in keys:
            return key.lower(), state["row"] if shown else -1
        elif key == "/" and headers:
            state["typing"] = True
        elif key == "q":
            raise Quit


def pick_by_number(title, headers, rows, shown, keys, message, state):
    print("\n" + title + ("\n\n" + message if message else "") + "\n")
    if shown:
        print("\n".join(table_lines(["#"] + list(headers) if headers else None,
                                    [[n] + list(rows[i]) for n, i in enumerate(shown, 1)])))
    else:
        print(yellow("  Nothing found."))
    hints = "".join("  [%s] %s" % kv for kv in keys.items() if kv[0] != "/")
    text = input("\n[number] open  [text] search%s  [Enter] back: " % hints).strip()
    if not text and state["query"]:
        state["query"] = ""
    elif not text:
        return "back", -1
    elif text.isdigit() and 1 <= int(text) <= len(shown):
        state["row"] = shown[int(text) - 1]
        return "open", state["row"]
    elif text.lower() in keys:
        return text.lower(), state["row"] if shown else -1
    else:
        state["query"] = text
    return None


def clear():
    """Clear the screen before a command started from the menu."""
    if interactive():
        print("\033[H\033[2J\033[3J", end="", flush=True)


def pause():
    input(dim("\nPress Enter to continue "))


def ask(prompt, default=None, check=None, initial=""):
    while True:
        value = read_line("%s%s: " % (prompt, " [%s]" % default if default else ""), initial).strip() or (default or "")
        problem = check(value) if check else (None if value else "This cannot be empty.")
        if not problem:
            return value
        print(yellow("  " + problem))


def confirm(prompt):
    return read_line("%s [Y/n]: " % prompt).strip().lower() in ("", "y", "yes")


# ---------- reading AWS files ----------

def config_path():
    return Path(os.environ.get("AWS_CONFIG_FILE") or "~/.aws/config").expanduser()


def credentials_path():
    return Path(os.environ.get("AWS_SHARED_CREDENTIALS_FILE") or "~/.aws/credentials").expanduser()


def norm_url(url):
    """Compare form of a start URL: ignores case, '#/' fragments and a trailing slash."""
    return url.strip().split("#")[0].rstrip("/").lower()


def parse_ini(raw, path):
    parser = configparser.RawConfigParser(strict=False, default_section="\0none")
    try:
        parser.read_string(raw.decode("utf-8-sig"))
    except (configparser.Error, UnicodeDecodeError) as exc:
        raise ToolError("Cannot read %s: %s" % (path, exc))
    return parser


def section_words(section):
    try:
        return shlex.split(section)
    except ValueError:
        return section.split()


def load_config(raw=None):
    """Return ({session name: Session}, [Profile]) from the config and credentials files."""
    path = config_path()
    if raw is None:
        raw = path.read_bytes() if path.exists() else b""
    ini = parse_ini(raw, path)
    sessions, bodies = OrderedDict(), OrderedDict()
    for section in ini.sections():
        words, body = section_words(section), dict(ini.items(section))
        if len(words) == 2 and words[0] == "sso-session":
            sessions[words[1]] = Session(words[1], body.get("sso_start_url", ""), body.get("sso_region", ""))
        elif len(words) == 2 and words[0] == "profile":
            bodies[words[1]] = body
        elif words == ["default"]:
            bodies["default"] = body
    creds = credentials_path()
    if creds.exists():
        ini = parse_ini(creds.read_bytes(), creds)
        for section in ini.sections():
            # Only note that keys exist; never keep or print them.
            if ini.has_option(section, "aws_access_key_id"):
                bodies.setdefault(section, {})["aws_access_key_id"] = "yes"
    return sessions, [make_profile(n, b, sessions) for n, b in bodies.items()]


def make_profile(name, body, sessions):
    region, role = body.get("region", ""), body.get("sso_role_name", "")
    account = body.get("sso_account_id", "")
    if body.get("sso_session"):
        sess = sessions.get(body["sso_session"])
        return Profile(name, "sso", body["sso_session"], sess.url if sess else "", account, role, region)
    if body.get("sso_start_url"):
        return Profile(name, "sso-legacy", body["sso_start_url"], body["sso_start_url"], account, role, region)
    if body.get("role_arn"):
        parts = body["role_arn"].split(":", 5)
        account, role = (parts[4], parts[5].split("/", 1)[-1]) if len(parts) == 6 else ("", body["role_arn"])
        return Profile(name, "assume-role", "Assume role", "", account, role, region)
    if body.get("aws_access_key_id"):
        return Profile(name, "access-key", "Access key", "", "", "", region)
    if body.get("login_session"):
        return Profile(name, "aws-login", "aws login", "", "", "", region)
    return Profile(name, "other", "Other", "", "", "", region)


# ---------- SSO token and portal API ----------

def token_path(cache_key):
    return Path("~/.aws/sso/cache").expanduser() / (hashlib.sha1(cache_key.encode()).hexdigest() + ".json")


def parse_time(text):
    stamp = datetime.fromisoformat(text.replace("UTC", "+00:00").replace("Z", "+00:00"))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def read_token(cache_key, url):
    """Return the cached SSO token as a dict with 'expires', or None."""
    path = token_path(cache_key)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        data["expires"] = parse_time(data["expiresAt"])
        data["accessToken"]
    except (OSError, ValueError, KeyError, AttributeError):
        return None
    return data if norm_url(data.get("startUrl", "")) == norm_url(url) else None


def token_valid(token):
    return bool(token) and (token["expires"] - datetime.now(timezone.utc)).total_seconds() > 60


def can_refresh(token):
    """True when the token can be tried for a silent renewal (AWS may still refuse it)."""
    if not token or not all(token.get(k) for k in ("refreshToken", "clientId", "clientSecret")):
        return False
    try:
        return parse_time(token["registrationExpiresAt"]) > datetime.now(timezone.utc)
    except (KeyError, ValueError, AttributeError):
        return False


def token_text(token):
    if token_valid(token):
        return "logged in until " + token["expires"].astimezone().strftime("%d %b %H:%M")
    if can_refresh(token):
        return "expired (may renew without browser)"
    return "not logged in / expired"


def token_status(token):
    return tint(token_text(token))


def refresh_token(sess):
    """Renew the cached token without a browser. Returns True on success; the cache is kept on failure."""
    token = read_token(sess.name, sess.url)
    if not can_refresh(token):
        return False
    suffix = "amazonaws.com.cn" if sess.region.startswith("cn-") else "amazonaws.com"
    body = {"grantType": "refresh_token", "clientId": token["clientId"],
            "clientSecret": token["clientSecret"], "refreshToken": token["refreshToken"]}
    req = urllib.request.Request("https://oidc.%s.%s/token" % (sess.region, suffix),
                                 data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            fresh = json.load(resp)
        expires = datetime.now(timezone.utc) + timedelta(seconds=int(fresh["expiresIn"]))
        access = fresh["accessToken"]
    except (urllib.error.URLError, OSError, ValueError, KeyError):
        return False
    path = token_path(sess.name)
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(accessToken=access, expiresAt=expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
                refreshToken=fresh.get("refreshToken") or token["refreshToken"])
    fd, tmp = tempfile.mkstemp(prefix=".token-", dir=str(path.parent))  # created private to this user
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp, str(path))
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return True


def aws_cli():
    exe = shutil.which("aws")
    if not exe:
        raise ToolError("AWS CLI v2 not found. Install it first: https://aws.amazon.com/cli/")
    return exe


def session_block(sess):
    return ["[sso-session %s]" % sess.name, "sso_start_url = " + sess.url,
            "sso_region = " + sess.region, "sso_registration_scopes = sso:account:access"]


def get_token(sess, device_code=False):
    """Return a working access token: cached, then silently renewed, then through a login."""
    if not token_valid(read_token(sess.name, sess.url)) and not refresh_token(sess):
        login(sess, device_code)
    return read_token(sess.name, sess.url)["accessToken"]


def no_browser_here():
    """True over SSH, or on Linux without a desktop. A browser login cannot finish there."""
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return True
    return sys.platform.startswith("linux") and not any(
        os.environ.get(k) for k in ("DISPLAY", "WAYLAND_DISPLAY", "WSL_DISTRO_NAME"))


def login(sess, device_code=False):
    device_code = device_code or no_browser_here()
    with SCREEN.suspended():
        if device_code:
            print("\nLogging in to %s. Open the link below on any device, "
                  "such as your PC, and check that the code matches." % bold(sess.name))
        else:
            print("\nYour browser will open to log in to %s. Sign in and click Allow." % bold(sess.name))
        print(dim("Press Ctrl+C to cancel."), flush=True)
        # Log in through a temporary config, so a failed login leaves the real one untouched.
        fd, tmp = tempfile.mkstemp(prefix="awsprofiles-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("\n".join(session_block(sess)) + "\n")
            env = {k: v for k, v in os.environ.items() if k not in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE")}
            env["AWS_CONFIG_FILE"] = tmp
            cmd = [aws_cli(), "sso", "login", "--sso-session", sess.name]
            code = subprocess.call(cmd + (["--use-device-code"] if device_code else []), env=env)
        except KeyboardInterrupt:
            raise Cancelled from None
        finally:
            os.unlink(tmp)
    if code != 0 or not token_valid(read_token(sess.name, sess.url)):
        raise ToolError("Login to %s failed. Check the IDC link and IDC region (%s)." % (sess.name, sess.region))


def portal_get(region, path, params, token, key):
    """GET every page of an IDC portal list call."""
    suffix = "amazonaws.com.cn" if region.startswith("cn-") else "amazonaws.com"
    items, params = [], dict(params, max_result=100)
    while True:
        url = "https://portal.sso.%s.%s%s?%s" % (region, suffix, path, urllib.parse.urlencode(params))
        req = urllib.request.Request(url, headers={"x-amz-sso_bearer_token": token})
        for attempt in range(6):
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    page = json.load(resp)
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 401:
                    raise ToolError("AWS rejected the token. Run 'awsprofiles.py renew' and try again.")
                if exc.code not in (429, 500, 502, 503) or attempt == 5:
                    raise ToolError("AWS returned HTTP %s for %s" % (exc.code, path))
            except (urllib.error.URLError, OSError) as exc:
                if attempt == 5:
                    raise ToolError("Cannot connect to AWS: %s" % exc)
            time.sleep(0.4 * 2 ** attempt)
        items += page.get(key) or []
        if not page.get("nextToken"):
            return items
        params["next_token"] = page["nextToken"]


def fetch_accounts(sess, token):
    """Return [(account id, account name, [role names])] sorted by name."""
    accounts = portal_get(sess.region, "/assignment/accounts", {}, token, "accountList")

    def roles(acc):
        found = portal_get(sess.region, "/assignment/roles", {"account_id": acc["accountId"]}, token, "roleList")
        return sorted(r["roleName"] for r in found if ROLE_RE.match(r["roleName"]))
    with ThreadPoolExecutor(max_workers=6) as pool:
        role_lists = list(pool.map(roles, accounts))
    result = [(a["accountId"], a.get("accountName") or a["accountId"], r) for a, r in zip(accounts, role_lists)]
    return sorted(result, key=lambda x: x[1].lower())


# ---------- planning ----------

LIMITED = re.compile(r"network|database|dba|system|security|billing|support|audit|read|view", re.I)


def admin_role(roles):
    """Pick the full-admin permission set by name, or None. Job-specific admins do not count."""
    for exact in ("AdministratorAccess", "AWSAdministratorAccess"):
        if exact in roles:
            return exact
    for role in roles:
        plain = re.sub(r"[^a-z]", "", role.lower())
        if LIMITED.search(role):
            continue
        if plain.endswith("administratoraccess") or plain in (
                "admin", "admins", "administrator", "administrators", "adminaccess", "fulladmin"):
            return role
    return None


def clean(text):
    return re.sub(r"-{2,}", "-", re.sub(r"[^A-Za-z0-9._-]+", "-", text)).strip("-.")


def default_suffix(role):
    base = re.sub(r"^AWS(?=[A-Z])", "", role)
    base = re.sub(r"(?<=.)Access$", "", base)
    return clean(base).lower() or "role"


def ask_role(roles, accounts):
    """Ask what to do for accounts with no admin role. Returns (role, suffix) or None to skip."""
    print("\n" + yellow("No admin permission set on %d account(s):" % len(accounts)))
    for account, name in accounts:
        print("  - %s (%s)" % (name, account))
    print("Available permission sets:")
    for i, role in enumerate(roles, 1):
        print("  %d) %s" % (i, role))

    def check(value):
        ok = value == "0" or (value.isdigit() and 1 <= int(value) <= len(roles))
        return None if ok else "Enter a number from 0 to %d." % len(roles)
    choice = int(ask("Choose a number (0 = skip)", "0", check))
    if choice == 0:
        return None
    role = roles[choice - 1]
    suffix = ask("Profile name ending", default_suffix(role),
                 lambda v: None if NAME_RE.match(v) else "Use only letters, numbers, '-', '_' or '.'.")
    return role, suffix


def build_plan(sess, accounts, profiles, interactive):
    """Return (new [Planned], existing [(account name, profile)], skipped [(account name, reason)])."""
    mine = [p for p in profiles if p.url and norm_url(p.url) == norm_url(sess.url)]
    by_role = {(p.account, p.role): p.name for p in mine}
    admin_of = {p.account: p.name for p in mine if admin_role([p.role])}
    wanted, existing, skipped, no_admin = [], [], [], OrderedDict()
    for account, name, roles in accounts:
        role = admin_role(roles)
        if account in admin_of:
            existing.append((name, admin_of[account]))
        elif role:
            wanted.append((account, name, role, "admin"))
        elif not roles:
            skipped.append((name, "no permission sets"))
        else:
            known = [by_role[(account, r)] for r in roles if (account, r) in by_role]
            if known:
                existing.append((name, ", ".join(known)))
            else:
                no_admin.setdefault(tuple(roles), []).append((account, name))
    for roles, group in no_admin.items():
        choice = None
        if interactive:
            with SCREEN.suspended():  # these questions need the normal screen
                choice = ask_role(list(roles), group)
        for account, name in group:
            if choice:
                wanted.append((account, name) + choice)
            else:
                skipped.append((name, "no admin; has: " + ", ".join(roles)))

    names = Counter("%s-%s-%s" % (sess.name, clean(n) or a, s) for a, n, _, s in wanted)
    taken, new = {p.name for p in profiles}, []
    for account, name, role, suffix in wanted:
        label = clean(name) or account
        profile = "%s-%s-%s" % (sess.name, label, suffix)
        if names[profile] > 1 or profile in taken:  # same name, different account or role
            profile = "%s-%s-%s-%s" % (sess.name, label, account, suffix)
        if profile in taken:
            skipped.append((name, "name %s is already used" % profile))
            continue
        taken.add(profile)
        new.append(Planned(profile, account, name, role))
    return new, existing, skipped


# ---------- writing ----------

def append_config(blocks, original):
    """Append blocks to the config. Returns the backup path (None for a new file)."""
    eol = "\r\n" if b"\r\n" in original else "\n"
    text = "".join(eol.join(b) + eol for b in blocks)
    if original and not original.endswith(b"\n"):
        text = eol + text
    return write_config(original + text.encode("utf-8"), original)


def write_config(updated, original):
    """Back up the config, then replace it. Returns the backup path (None for a new file)."""
    load_config(updated)  # must still parse before anything is written
    return replace_file(config_path(), updated, original)


def replace_file(path, updated, original):
    """Back up a file, then replace it. Refuses if it no longer holds the original content."""
    path = Path(os.path.realpath(str(path)))
    current = path.read_bytes() if path.exists() else b""
    if current != original:
        raise ToolError("%s changed while this was running, so it was not written. Try again." % path.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if path.exists():
        stem = "%s.bak-%s" % (path.name, datetime.now().strftime("%Y%m%d-%H%M%S"))
        backup, n = path.with_name(stem), 1
        while backup.exists():
            backup, n = path.with_name("%s-%d" % (stem, n)), n + 1
        shutil.copy2(str(path), str(backup))
    fd, tmp = tempfile.mkstemp(prefix=".config-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(updated)
        if backup:
            shutil.copymode(str(path), tmp)
        os.replace(tmp, str(path))
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return backup


# ---------- delete ----------

def remove_sections(raw, targets):
    """Return the config without some sections. targets holds section names as word tuples.

    Works on lines, so everything else, comments included, stays exactly as it was.
    """
    chunks = [(None, [])]
    for line in raw.splitlines(keepends=True):
        header = re.match(rb"(?:\xef\xbb\xbf)?\[(.+)\]", line)
        if header:
            chunks.append((tuple(section_words(header.group(1).decode("utf-8"))), []))
        chunks[-1][1].append(line)
    kept = []
    for name, lines in chunks:
        if name not in targets:
            kept += lines
            continue
        # Comments after the last setting usually describe the next section, so keep them.
        last = max(i for i, x in enumerate(lines) if x.strip() and x.lstrip()[:1] not in (b"#", b";"))
        if any(x.strip() for x in lines[last + 1:]):
            kept += lines[last + 1:]
    return b"".join(kept)


def delete_from_config(names, session=None):
    """Delete profiles, and optionally an sso-session. Returns the backup path."""
    path = config_path()
    original = path.read_bytes() if path.exists() else b""
    sessions, profiles = load_config(original)
    missing = sorted(set(names) - {p.name for p in profiles})
    if missing:
        raise ToolError("Profile not found: %s" % ", ".join(missing))
    creds = credentials_path()
    stored = set(parse_ini(creds.read_bytes(), creds).sections()) & set(names) if creds.exists() else set()
    if stored:
        raise ToolError("%s has access keys in %s. Delete those by hand; nothing was changed."
                        % (", ".join(sorted(stored)), creds))
    targets = {("profile", n) for n in names} | ({("default",)} if "default" in names else set())
    if session:
        targets.add(("sso-session", session))
    updated = remove_sections(original, targets)
    left_sessions, left = load_config(updated)
    if (list(left_sessions) != [n for n in sessions if n != session]
            or left != [p for p in profiles if p.name not in names]):
        raise ToolError("Could not delete safely, so nothing was changed. Edit %s by hand." % path)
    return write_config(updated, original)


def used_as_source(names):
    """Names of other profiles that get their credentials from these ones."""
    path = config_path()
    ini, found = parse_ini(path.read_bytes(), path), []
    for section in ini.sections():
        own = section_words(section)[-1]
        if own not in names and ini.get(section, "source_profile", fallback=None) in names:
            found.append(own)
    return found


def confirm_delete(names, session=None):
    """Ask before deleting. The safe choice is selected first."""
    title = "Delete IDC '%s' and its %d profile(s)?" % (session, len(names)) if session else (
        "Delete %d profile(s)?" % len(names))
    lines = [bold(red(title)), ""] + ["  " + n for n in names[:8]]
    if len(names) > 8:
        lines.append(dim("  ... and %d more" % (len(names) - 8)))
    users = used_as_source(names)
    if users:
        lines += ["", yellow("  These profiles use them as source_profile and will stop working: " + ", ".join(users))]
    lines += ["", dim("  Only this computer's AWS config changes. A backup is made first.")]
    with SCREEN:
        action, row = pick("\n".join(lines), None, [["Cancel"], ["Delete"]])
    return action == "open" and row == 1


def delete_flow(names, session=None):
    """Confirm and delete from an explorer page. Returns (deleted, message)."""
    try:
        if not confirm_delete(names, session):
            return False, dim("Not deleted.")
        backup = delete_from_config(names, session)
    except (ToolError, OSError) as exc:
        return False, red(str(exc))
    what = "IDC %s and %d profile(s)" % (session, len(names)) if session else ", ".join(names)
    return True, green("Deleted %s." % what) + dim("  Backup: %s" % backup.name)


def cmd_delete(args):
    sessions, profiles = load_config()
    names = list(OrderedDict.fromkeys(args.name))
    if bool(names) == bool(args.group):
        raise ToolError("Give profile names, or --group with one IDC session name.")
    if args.group:
        if args.group not in sessions:
            raise ToolError("Unknown session: %s. Available: %s" % (args.group, ", ".join(sessions)))
        names = [p.name for p in profiles if p.group == args.group and p.kind == "sso"]
    missing = [n for n in names if n not in {p.name for p in profiles}]
    if missing:
        raise ToolError("Profile not found: %s" % ", ".join(missing))
    if not args.yes and not confirm_delete(names, args.group):
        raise Cancelled
    backup = delete_from_config(names, args.group)
    print(green("Deleted %d profile(s)%s." % (len(names), " and IDC " + args.group if args.group else "")))
    print("Backup: %s" % backup)
    return 0


# ---------- edit ----------

def edit_sections(raw, name, new_name, region):
    """Return the config with one profile renamed and its region set. Other lines stay as they are."""
    eol = b"\r\n" if b"\r\n" in raw else b"\n"
    own = {("profile", name)} | ({("default",)} if name == "default" else set())
    chunks = [(None, [])]
    for line in raw.splitlines(keepends=True):
        header = re.match(rb"(?:\xef\xbb\xbf)?\[(.+)\]", line)
        if header:
            chunks.append((tuple(section_words(header.group(1).decode("utf-8"))), []))
        chunks[-1][1].append(line)
    for section, lines in chunks:
        if section in own:
            if new_name != name:
                lines[0] = re.sub(rb"\[.+\]", ("[profile %s]" % new_name).encode(), lines[0], count=1)
            if region:
                setting = b"region = " + region.encode()
                at = [i for i, x in enumerate(lines) if re.match(rb"region\s*[=:]", x, re.I)]
                for i in at:
                    lines[i] = setting + lines[i][len(lines[i].rstrip(b"\r\n")):]
                if not at:
                    last = max(i for i, x in enumerate(lines) if x.strip() and x.lstrip()[:1] not in (b"#", b";"))
                    if not lines[last].endswith(b"\n"):
                        lines[last] += eol
                    lines.insert(last + 1, setting + eol)
        elif section and new_name != name:
            for i, line in enumerate(lines):
                if re.match(rb"source_profile\s*[=:]\s*" + re.escape(name.encode()) + rb"\s*$", line, re.I):
                    lines[i] = b"source_profile = " + new_name.encode() + line[len(line.rstrip(b"\r\n")):]
    return b"".join(line for _, lines in chunks for line in lines)


def section_map(raw, path):
    ini = parse_ini(raw, path)
    return {" ".join(section_words(x)): dict(ini.items(x)) for x in ini.sections()}


def check_new_name(new_name, name, taken):
    if new_name == name:
        return None
    if name == "default":
        return "The default profile cannot be renamed."
    if not NAME_RE.match(new_name):
        return "Use only letters, numbers, '-', '_' or '.', without spaces."
    return "The name %s is already used." % new_name if new_name in taken or new_name == "default" else None


def edit_in_config(name, new_name, region):
    """Rename a profile and/or change its region. Returns the backup path."""
    path = config_path()
    original = path.read_bytes() if path.exists() else b""
    before = section_map(original, path)
    key = "profile " + name if "profile " + name in before else name
    if key not in before or (key == name and name != "default"):
        raise ToolError("%s is not in %s, so it cannot be edited here." % (name, path))
    creds = credentials_path()
    stored = set(parse_ini(creds.read_bytes(), creds).sections()) if creds.exists() else set()
    problem = check_new_name(new_name, name, {p.name for p in load_config(original)[1]} | stored)
    if not problem and new_name != name and name in stored:
        problem = "%s has access keys in %s, so it cannot be renamed here." % (name, creds)
    if problem or (region and check_region(region)):
        raise ToolError(problem or check_region(region))
    updated = edit_sections(original, name, new_name, region)
    wanted = {("profile " + new_name if k == key and new_name != name else k): dict(v) for k, v in before.items()}
    if region:
        wanted["profile " + new_name if new_name != name else key]["region"] = region
    if new_name != name:
        for body in wanted.values():
            if body.get("source_profile") == name:
                body["source_profile"] = new_name
    if section_map(updated, path) != wanted:
        raise ToolError("Could not edit safely, so nothing was changed. Edit %s by hand." % path)
    return write_config(updated, original)


def edit_flow(prof, profiles):
    """Edit a profile from an explorer page. Returns (new name or None, message)."""
    name, region, message, state = prof.name, prof.region, "", new_state()
    taken = {p.name for p in profiles}
    while True:
        lines = [bold(cyan("Edit " + prof.name))]
        if name != prof.name:
            lines += ["", yellow("  Scripts that use the old name must be updated by you.")]
        rows = [["Name", name], ["Region", region or "-"], ["Save", ""], ["Cancel", ""]]
        action, row = pick("\n".join(lines), None, rows, message=message, state=state)
        message = ""
        if action == "back" or row == 3:
            return None, dim("Not changed.")
        try:
            if row == 0:
                SCREEN.notice(bold(cyan("New name")) + dim("  Enter to accept, Esc to go back, Ctrl+U to clear"))
                name = ask("\n  Name", None, initial=name,
                           check=lambda v: check_new_name(v, prof.name, taken) if v else "Type a name.")
            elif row == 1:
                region = pick_region(region or DEFAULT_REGION)
        except Cancelled:
            continue
        if row in (0, 1):
            if (name, region) != (prof.name, prof.region):
                state["row"] = 2
            continue
        if (name, region) == (prof.name, prof.region):
            return None, dim("Nothing changed.")
        try:
            backup = edit_in_config(prof.name, name, region if region != prof.region else None)
        except (ToolError, OSError) as exc:
            message = red(str(exc))
            continue
        return name, green("Saved %s (%s)." % (name, region or "no region")) + dim("  Backup: %s" % backup.name)


def cmd_edit(args):
    if args.name is None and args.region is None:
        raise ToolError("Give --name and/or --region with the new value.")
    backup = edit_in_config(args.profile, args.name or args.profile, args.region)
    print(green("Saved %s." % (args.name or args.profile)))
    print("Backup: %s" % backup)
    return 0


# ---------- add ----------

def check_url(value):
    parts = urllib.parse.urlsplit(value)
    if parts.scheme != "https" or "." not in parts.netloc or re.search(r"\s", value):
        return "The link must start with https://, for example https://d-xxxx.awsapps.com/start"
    return None


def check_region(value):
    return None if REGION_RE.match(value) else "That is not a valid region, for example ap-southeast-5."


def load_regions():
    """Return [(region, place)] from the installed AWS CLI, or from the built-in list."""
    exe = shutil.which("aws")
    base = Path(os.path.realpath(exe)).parent if exe else None
    for folder in ("awscli", "dist/awscli") if base else ():
        try:
            data = json.loads((base / folder / "botocore/data/endpoints.json").read_text(encoding="utf-8"))
            found = [(code, info.get("description", "")) for part in data["partitions"]
                     if "-iso" not in part["partition"] for code, info in sorted(part["regions"].items())]
        except (OSError, ValueError, KeyError, AttributeError):
            continue
        if found:
            return found
    return [tuple(line.split(" ", 1)) for line in REGIONS.splitlines()]


def pick_region(current):
    """Choose a region from a list that narrows down while typing. Raises Cancelled on Esc."""
    rows = [list(x) for x in load_regions()]
    if current and current not in [row[0] for row in rows]:
        rows.insert(0, [current, "current value"])
    state = new_state(complete=True)
    state["row"] = next((i for i, row in enumerate(rows) if row[0] == current), 0)
    title = bold(cyan("Choose a region")) + dim("  type a code such as ap, or a place such as malaysia")
    with SCREEN:
        action, row = pick(title, ["REGION", "PLACE"], rows, state=state)
    if action == "back":
        raise Cancelled
    return rows[row][0]


def choose_session(args, sessions):
    """Work out which IDC to use. Returns (Session, True when it is already in the config)."""
    def check_name(value):
        return None if NAME_RE.match(value) else "Use only letters, numbers, '-', '_' or '.', without spaces."

    def value_of(given, prompt, default, check):
        if given is None and not args.yes:
            return ask(prompt, default, check)
        given = given or default or ""
        if check(given):
            raise ToolError("%s: %s" % (prompt, check(given)))
        return given

    if sessions and not args.session and not args.yes:
        print("Existing IDCs: %s" % ", ".join(sessions))
        print(dim("Type an existing name to sync new accounts, or a new name to add an IDC."))
    name = value_of(args.session, "Session name", None, check_name)
    known = sessions.get(name)
    if known:
        if args.url and norm_url(args.url) != norm_url(known.url):
            raise ToolError("Session '%s' already exists with another link: %s. Use a different name."
                            % (name, known.url))
        if not known.url or not known.region:
            raise ToolError("Session '%s' in the config is incomplete (sso_start_url / sso_region)." % name)
        print("IDC '%s' is already in the config, syncing it: %s" % (name, known.url))
        return known, True
    url = value_of(args.url, "IDC link", None, check_url).split("#")[0]
    for other in sessions.values():
        if other.region and norm_url(other.url) == norm_url(url):
            print(yellow("This link already exists as session '%s'. Using '%s' to avoid a duplicate."
                         % (other.name, other.name)))
            return other, True
    found = re.search(r"\.portal\.([a-z0-9-]+)\.app\.aws", url)
    default = found.group(1) if found else DEFAULT_REGION
    if args.region is None and not args.yes and interactive():
        region = pick_region(default)
        print("Region: %s" % region)
    else:
        region = value_of(args.region, "Region", default, check_region)
    return Session(name, url, region), False


def profile_region(sess, profiles):
    """The region new profiles should get: what this IDC's profiles already use, else the IDC region."""
    used = Counter(p.region for p in profiles if p.group == sess.name and p.region)
    return used.most_common(1)[0][0] if used else sess.region


def profile_blocks(sess, new, region):
    return [["[profile %s]" % p.name, "sso_session = " + sess.name, "sso_account_id = " + p.account,
             "sso_role_name = " + p.role, "region = " + region] for p in new]


def sync_flow(name, sessions):
    """Add an IDC's missing profiles from an explorer page. Returns a message to show."""
    sess = sessions.get(name)
    if not sess or not sess.url or not sess.region:
        return yellow("This is not an IDC, so there is nothing to sync.")
    try:
        original = config_path().read_bytes()
        profiles = load_config(original)[1]
        SCREEN.notice("Syncing %s..." % name)
        accounts = fetch_accounts(sess, get_token(sess))
        new, existing, skipped = build_plan(sess, accounts, profiles, True)
        extra = ", %d skipped" % len(skipped) if skipped else ""
        if not new:
            return green("%s is up to date." % name) + dim("  %d account(s), %d with a profile%s" % (
                len(accounts), len(existing), extra))
        region = profile_region(sess, profiles)
        lines = [bold(cyan("Add %d new profile(s) to %s?" % (len(new), name))), ""]
        lines += ["  %s  %s  %s" % (p.name, dim(p.account), dim(p.role)) for p in new[:8]]
        if len(new) > 8:
            lines.append(dim("  ... and %d more" % (len(new) - 8)))
        lines += ["", dim("  Region %s, %d existing%s. A backup is made first." % (region, len(existing), extra))]
        action, row = pick("\n".join(lines), None, [["Add"], ["Cancel"]])
        if action != "open" or row != 0:
            return dim("Sync cancelled. Nothing was added.")
        backup = append_config(profile_blocks(sess, new, region), original)
    except (ToolError, OSError) as exc:
        return red(str(exc))
    return green("Added %d profile(s) to %s." % (len(new), name)) + dim("  Backup: %s" % backup.name)


def cmd_add(args):
    if interactive() and not args.yes:
        print(dim("Press Esc at any question to cancel.\n"))
    path = config_path()
    original = path.read_bytes() if path.exists() else b""
    sessions, profiles = load_config(original)
    sess, known = choose_session(args, sessions)
    region = args.profile_region or args.region or profile_region(sess, profiles)
    if check_region(region):
        raise ToolError(check_region(region))

    token = get_token(sess, args.device_code)
    print("\nFetching accounts and permission sets...")
    accounts = fetch_accounts(sess, token)
    new, existing, skipped = build_plan(sess, accounts, profiles, not args.yes)

    print("\n%s  %d account(s) | %s | %s | %s" % (
        bold(sess.name), len(accounts), green("%d new" % len(new)),
        dim("%d existing" % len(existing)), yellow("%d skipped" % len(skipped))))
    if new:
        print("\n" + bold("To be added") + " (region %s)" % region)
        table(["PROFILE", "ACCOUNT ID", "PERMISSION"], [[p.name, p.account, p.role] for p in new])
    if existing:
        print("\n" + bold("Already there, not changed"))
        table(["ACCOUNT", "PROFILE"], [list(row) for row in existing])
    if skipped:
        print("\n" + bold("Skipped"))
        table(["ACCOUNT", "REASON"], [list(row) for row in skipped])
    if not new:
        print("\nNo new profiles. Config not changed.")
        return 0
    if args.dry_run:
        print("\nDry run: config not changed.")
        return 0
    if not args.yes and not confirm("\nWrite %d profile(s) to %s?" % (len(new), path)):
        print("Cancelled. Config not changed.")
        return 1

    blocks = [] if known else [session_block(sess)]
    backup = append_config(blocks + profile_blocks(sess, new, region), original)
    print(green("\nDone: %d profile(s) added." % len(new)))
    if backup:
        print("Backup: %s" % backup)
    print("Try: aws sts get-caller-identity --profile %s" % new[0].name)
    return 0


# ---------- explorer ----------

def grouped(profiles, sessions):
    groups = OrderedDict((name, []) for name in sessions)
    for prof in profiles:
        groups.setdefault(prof.group, []).append(prof)
    for items in groups.values():
        items.sort(key=lambda p: p.name.lower())
    return groups


def notes_for(profiles):
    same = {}
    for p in profiles:
        if p.account and p.url:
            same.setdefault((norm_url(p.url), p.account, p.role), []).append(p.name)
    notes = {}
    for p in profiles:
        found = []
        twins = [n for n in same.get((norm_url(p.url), p.account, p.role), []) if n != p.name] if p.url else []
        if twins:
            found.append("same as " + ", ".join(twins))
        if p.kind == "sso" and not p.url:
            found.append("sso-session missing")
        if not p.region:
            found.append("no region")
        notes[p.name] = "; ".join(found)
    return notes


def group_header(name, items, sessions):
    sess = sessions.get(name)
    title = "%s  %s" % (bold(cyan(name)), dim("%d profile(s)" % len(items)))
    if sess:
        return "%s  %s\n  %s" % (title, token_status(read_token(name, sess.url)),
                                 dim("%s  (%s)" % (sess.url, sess.region)))
    if items and items[0].kind == "sso-legacy":
        return "%s  %s" % (title, token_status(read_token(name, name)))
    return title


def check_profiles(names):
    """Run sts get-caller-identity for each name. Returns {name: 'OK ...' or 'FAILED: ...'}."""
    exe = aws_cli()

    def one(name):
        try:
            run = subprocess.run([exe, "sts", "get-caller-identity", "--profile", name, "--output", "json"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=45)
        except subprocess.TimeoutExpired:
            return "FAILED: no answer in 45 seconds"
        if run.returncode == 0:
            return "OK " + json.loads(run.stdout.decode("utf-8"))["Account"]
        lines = run.stderr.decode("utf-8", "replace").strip().splitlines()
        return "FAILED: " + (lines[-1][:110] if lines else "exit code %d" % run.returncode)
    with ThreadPoolExecutor(max_workers=6) as pool:
        return dict(zip(names, pool.map(one, names)))


def matches(prof, text):
    return text.lower() in " ".join((prof.name, prof.group, prof.account, prof.role, prof.region)).lower()


def show_groups(groups, sessions, notes, checks=None):
    for name, items in groups.items():
        print("\n" + group_header(name, items, sessions))
        if not items:
            print(dim("  (no profiles)"))
            continue
        headers = ["PROFILE", "ACCOUNT ID", "PERMISSION", "REGION"]
        rows = [[p.name, p.account or "-", p.role or "-", p.region or "-"] for p in items]
        for title, extra in (("CHECK", checks), ("NOTE", notes)):
            if extra and any(extra.get(p.name) for p in items):
                headers.append(title)
                rows = [r + [extra.get(p.name, "")] for r, p in zip(rows, items)]
        table(headers, rows)


def cmd_list(args):
    sessions, profiles = load_config()
    notes = notes_for(profiles)
    shown = [p for p in profiles if matches(p, args.text)] if args.text else profiles
    if args.group:
        shown = [p for p in shown if p.group == args.group]
    if args.json:
        print(json.dumps([dict(p._asdict(), note=notes[p.name]) for p in shown], indent=2, ensure_ascii=False))
        return 0
    if not shown:
        print("No matching profiles.")
        return 1
    checks = check_profiles([p.name for p in shown]) if args.check else None
    everything = not args.text and not args.group
    groups = grouped(shown, sessions if everything else {})
    show_groups(groups, sessions, notes, checks)
    print("\n%d profile(s) in %d group(s)" % (len(shown), len(groups)))
    return 1 if checks and any(not v.startswith("OK") for v in checks.values()) else 0


def copy_text(text):
    """Copy text to the clipboard. Returns a message to show."""
    for cmd in (["clip"] if os.name == "nt" else ["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"],
                ["xsel", "--clipboard", "--input"], ["clip.exe"]):
        exe = shutil.which(cmd[0])
        if not exe:
            continue
        try:
            done = subprocess.run([exe] + cmd[1:], input=text.encode(), stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if done.returncode == 0:
            return green("Copied: ") + text
    if not interactive():
        return yellow("No clipboard program found. Copy it by hand: ") + text
    # Ask the terminal itself to copy; this also works over SSH in most modern terminals.
    sys.stdout.write("\033]52;c;%s\a" % base64.b64encode(text.encode()).decode())
    sys.stdout.flush()
    return yellow("Sent to the terminal's clipboard (if it allows that): ") + text


def profile_screen(prof, sessions, note):
    """Show one profile. Returns (profile to select, message) for the list page."""
    lines = [bold(cyan(prof.name)), ""]
    for label, value in (("Group", prof.group), ("Account ID", prof.account), ("Permission", prof.role),
                         ("Region", prof.region), ("Link", prof.url), ("Note", note)):
        if value:
            lines.append("  %-11s %s" % (label, value))
    lines += ["", dim("  Use it in a terminal:"),
              "  PowerShell  $env:AWS_PROFILE = '%s'" % prof.name,
              "  Bash        export AWS_PROFILE='%s'" % prof.name,
              "  Once        aws s3 ls --profile \"%s\"" % prof.name]
    message, state = "", new_state()
    while True:
        actions = [["Test connection"], ["Renew token"], ["Edit name or region"], ["Delete profile"], ["Back"]]
        action, row = pick("\n".join(lines), None, actions, {"c": "copy name"}, message, state)
        if action == "back" or (action == "open" and row == 4):
            return None, ""
        if action == "c":
            message = copy_text(prof.name)
            continue
        if row == 0:
            SCREEN.notice("Testing %s..." % prof.name)
            message = tint(check_profiles([prof.name])[prof.name])
        elif row == 2:
            changed, message = edit_flow(prof, load_config()[1])
            if changed:
                return changed, message
        elif row == 3:
            deleted, message = delete_flow([prof.name])
            if deleted:
                return None, message
        else:
            message = renew_group(prof.group, sessions, [prof])


def profiles_screen(group=None, typing=False):
    """Browse the profiles of one group, or of all groups."""
    message, state, focus = "", new_state(typing), None
    while True:
        sessions, profiles = load_config()
        groups, notes = grouped(profiles, sessions), notes_for(profiles)
        items = groups.get(group, []) if group else [p for members in groups.values() for p in members]
        if focus:  # a rename can move the profile to another row
            state["row"], focus = next((i for i, p in enumerate(items) if p.name == focus), state["row"]), None
        headers = ["PROFILE", "ACCOUNT ID", "PERMISSION", "REGION"]
        rows = [[p.name, p.account or "-", p.role or "-", p.region or "-"] for p in items]
        if not group:
            headers.append("GROUP")
            rows = [row + [p.group] for row, p in zip(rows, items)]
        if any(notes[p.name] for p in items):
            headers.append("NOTE")
            short = {n: ", ".join("duplicate" if t.startswith("same as") else t for t in text.split("; "))
                     for n, text in notes.items()}
            rows = [row + [short[p.name]] for row, p in zip(rows, items)]
        title = group_header(group, items, sessions) if group else "%s  %s" % (
            bold(cyan("All profiles")), dim("%d profile(s)" % len(items)))
        keys = OrderedDict([("s", "sync"), ("r", "renew token")] if group in sessions else [])
        keys.update([("c", "copy name"), ("e", "edit"), ("d", "delete")])
        action, row = pick(title, headers, rows, keys, message, state)
        message = ""
        if action == "back":
            return
        if action == "r":
            message = renew_group(group, sessions, items)
        elif action == "s":
            message = sync_flow(group, sessions)
        elif action == "c":
            message = copy_text(items[row].name) if row >= 0 else ""
        elif action == "d":
            message = delete_flow([items[row].name])[1] if row >= 0 else ""
        elif action == "e":
            focus, message = edit_flow(items[row], profiles) if row >= 0 else (None, "")
        else:
            focus, message = profile_screen(items[row], sessions, notes[items[row].name])


def cmd_explore(_args=None):
    message, state = "", new_state()
    with SCREEN:
        while True:
            sessions, profiles = load_config()
            groups = grouped(profiles, sessions)
            names = list(groups)
            rows = [[n, len(groups[n]), token_text(read_token(n, sessions[n].url)) if n in sessions else "-",
                     sessions[n].region if n in sessions else "-"] for n in names]
            keys = {"/": "search all profiles", "s": "sync", "r": "renew token", "d": "delete IDC"}
            action, row = pick(bold(cyan("AWS Profiles Explorer")), ["GROUP", "PROFILES", "LOGIN", "IDC REGION"],
                               rows, keys, message, state)
            message = ""
            if action == "back":
                return 0
            if action == "/":
                profiles_screen(typing=True)
            elif action == "r" and row >= 0:
                message = renew_group(names[row], sessions, groups[names[row]])
            elif action == "s" and row >= 0:
                message = sync_flow(names[row], sessions)
            elif action == "d" and row >= 0:
                if names[row] in sessions:
                    message = delete_flow([p.name for p in groups[names[row]]], names[row])[1]
                else:
                    message = yellow("This is not an IDC. Open the group and delete its profiles one by one.")
            elif action == "open":
                profiles_screen(names[row])


# ---------- renew ----------

def renew_session(sess, device_code=False, browser=True):
    """Renew one IDC token. Returns (ok, message)."""
    if refresh_token(sess):
        return True, "%s: renewed without browser, %s" % (sess.name, token_status(read_token(sess.name, sess.url)))
    if not browser:
        return False, "%s: %s" % (sess.name, red("cannot renew without a browser login"))
    login(sess, device_code)
    return True, "%s: %s" % (sess.name, token_status(read_token(sess.name, sess.url)))


def renew_group(name, sessions, items):
    """Renew from an explorer page. Returns a message to show."""
    sess = sessions.get(name)
    try:
        if sess and sess.url and sess.region:
            SCREEN.notice("Renewing %s..." % name)
            return renew_session(sess)[1]
        if items and items[0].kind == "sso-legacy":
            with SCREEN.suspended():
                extra = ["--use-device-code"] if no_browser_here() else []
                code = subprocess.call([aws_cli(), "sso", "login", "--profile", items[0].name] + extra)
            return green("Logged in.") if code == 0 else red("Login failed.")
    except ToolError as exc:
        return red(str(exc))
    return yellow("This is not an SSO profile, so there is no token to renew.")


def choose_sessions(sessions):
    names = list(sessions)
    rows = [[n, token_text(read_token(n, sessions[n].url))] for n in names]
    with SCREEN:
        action, row = pick(bold(cyan("Renew SSO tokens")), ["SESSION", "LOGIN"], rows, {"a": "renew all expired"})
    if action == "back":
        return []
    if action == "a":
        return [n for n in names if not token_valid(read_token(n, sessions[n].url))]
    return [names[row]]


def cmd_renew(args):
    sessions = OrderedDict((n, s) for n, s in load_config()[0].items() if s.url and s.region)
    if not sessions:
        raise ToolError("No sso-session in the config yet. Run 'add' first.")
    unknown = [n for n in args.session if n not in sessions]
    if unknown:
        raise ToolError("Unknown session: %s. Available: %s" % (", ".join(unknown), ", ".join(sessions)))
    names = args.session or (list(sessions) if args.all else choose_sessions(sessions))
    if not names:
        print("Nothing to renew.")
        return 0
    failed = 0
    for name in names:
        try:
            ok, message = renew_session(sessions[name], args.device_code, not args.no_browser)
        except Cancelled:
            raise
        except ToolError as exc:
            ok, message = False, red(str(exc))
        failed += not ok
        print(message, flush=True)
    return 1 if failed else 0


# ---------- short command ----------

BACKUP_PREFIX = "awstool-backup-"
BACKUP_HELP = """\
How to restore on a new computer

1. Install Python 3.8 or newer, and AWS CLI v2.
2. Extract this zip and open a terminal in the extracted folder.
3. Run:  python awsprofiles.py restore "PATH OF THE ZIP FILE"
   (on Linux and macOS use python3)
4. Log in again:  python awsprofiles.py renew
5. Optional, for the short command:  move awsprofiles.py to a folder you
   will keep, then run:  python awsprofiles.py install

This zip holds your AWS config and is not encrypted. Keep it private.
"""
MAX_BACKUP_BYTES = 20 * 1024 * 1024
Backup = namedtuple("Backup", "path files created computer")  # files: {"config": bytes, "credentials": bytes}


def backup_folder():
    return Path(__file__).resolve().parent / "backups"


def typed_path(text):
    """A path as people paste it: quotes, ~ and variables are fine."""
    return Path(os.path.expandvars(text.strip().strip("\"'"))).expanduser()


def read_optional(path):
    return path.read_bytes() if path.exists() else b""


def count_text(raw):
    """Short description of a config, for example '3 IDC, 40 profiles'."""
    names = [section_words(x) for x in parse_ini(raw, "config").sections()]
    return "%d IDC, %d profiles" % (sum(n[:1] == ["sso-session"] for n in names),
                                    sum(n[:1] == ["profile"] or n == ["default"] for n in names))


def has_keys(files):
    return any(ini.has_option(x, "aws_access_key_id") for ini in (parse_ini(v, k) for k, v in files.items())
               for x in ini.sections())


def save_backup(place=None, keys=True, with_tool=False):
    """Write the config and credentials to one zip. place is a folder or a .zip name. Returns a Backup.

    with_tool also stores this script and a short guide. A restore never reads or runs those.
    """
    files = {"config": read_optional(config_path())}
    if keys:
        files["credentials"] = read_optional(credentials_path())
    files = {name: raw for name, raw in files.items() if raw.strip()}
    if not files:
        raise ToolError("There is nothing to back up: no AWS config was found at %s." % config_path())
    for name, raw in files.items():
        parse_ini(raw, name)
    target = place or backup_folder()
    if target.suffix.lower() != ".zip":
        stem = BACKUP_PREFIX + datetime.now().strftime("%Y%m%d-%H%M%S")
        folder, target, n = target, target / (stem + ".zip"), 1
        while target.exists():
            target, n = folder / ("%s-%d.zip" % (stem, n)), n + 1
    elif target.exists():
        raise ToolError("%s already exists. Choose another name." % target)
    info = {"tool": COMMAND, "created": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "computer": platform.node(), "sha256": {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}}
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".backup-", dir=str(target.parent))  # only this user can read it
    try:
        with os.fdopen(fd, "wb") as handle, zipfile.ZipFile(handle, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("backup.json", json.dumps(info, indent=2))
            for name, raw in files.items():
                archive.writestr(name, raw)
            if with_tool:
                archive.writestr("awsprofiles.py", Path(__file__).resolve().read_bytes())
                archive.writestr("HOW-TO-RESTORE.txt", BACKUP_HELP)
        if open_backup(Path(tmp)).files != files:
            raise ToolError("The backup could not be read back correctly, so it was not kept.")
        os.replace(tmp, str(target))
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return Backup(target, files, info["created"], info["computer"])


def open_backup(path):
    """Read and check a backup zip, or a plain config file such as config.bak-..."""
    if not path.is_file():
        raise ToolError("File not found: %s" % path)
    if path.stat().st_size > MAX_BACKUP_BYTES:
        raise ToolError("%s is too large to be an AWS config backup." % path)
    created = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    computer = "-"
    if zipfile.is_zipfile(str(path)):
        try:
            with zipfile.ZipFile(str(path)) as archive:
                sizes = {x.filename: x.file_size for x in archive.infolist()}
                if "backup.json" not in sizes or sum(sizes.values()) > MAX_BACKUP_BYTES:
                    raise ToolError("%s is not a backup made by this tool." % path)
                info = json.loads(archive.read("backup.json").decode("utf-8"))
                files = {n: archive.read(n) for n in ("config", "credentials") if n in sizes}
            sums = {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}
            if not files or info["sha256"] != sums:
                raise ToolError("%s is damaged: its content does not match its checksum." % path)
            created, computer = re.sub(r"[^\d :-]", "", str(info["created"]))[:19], clean(str(info["computer"]))
        except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError,
                ValueError, KeyError, TypeError) as exc:
            raise ToolError("Cannot read the backup %s: %s" % (path, exc))
    elif path.suffix.lower() == ".zip":
        raise ToolError("%s is damaged or is not a zip file." % path)
    else:
        files = {"config": path.read_bytes()}
        if not any(section_words(x)[0:1] in (["profile"], ["sso-session"], ["default"])
                   for x in parse_ini(files["config"], path).sections()):
            raise ToolError("%s is not a backup or an AWS config file." % path)
    for name, raw in files.items():
        parse_ini(raw, "%s in %s" % (name, path))
    return Backup(path, files, created, computer)


def find_backups(extra=()):
    """Backups in the usual folders, newest first. Unreadable files are left out."""
    home = Path.home()
    folders = list(extra) or [backup_folder(), backup_folder().parent, backup_folder().parent.parent, Path.cwd(), home,
                              home / "Desktop", home / "Documents", home / "Downloads"]
    found = OrderedDict()
    for folder in folders:
        try:
            for path in folder.glob("*.zip" if extra else BACKUP_PREFIX + "*.zip"):
                key = os.path.normcase(os.path.realpath(str(path)))
                if key not in found:
                    with contextlib.suppress(ToolError, OSError):
                        found[key] = open_backup(path)
        except OSError:
            continue
    return sorted(found.values(), key=lambda b: b.created, reverse=True)


def cmd_backup(args):
    place, with_tool = typed_path(args.place) if args.place else None, args.with_tool
    if not with_tool and interactive() and not args.yes:
        with SCREEN:
            action, row = pick(bold("What do you want to back up?"), None, [
                ["Config and " + COMMAND, "also this script and a short guide, for a new computer"],
                ["Config only", "just the AWS profiles"]])
        if action == "back":
            raise Cancelled
        with_tool = row == 0
    if not place and interactive() and not args.yes:
        print("Save the backup to a folder, for example a USB drive. Press Enter to use the default.")
        place = typed_path(ask("Folder", str(backup_folder())))
    done = save_backup(place, not args.no_keys, with_tool)
    print(green("\nBackup saved and checked: ") + bold(str(done.path)))
    print("Contains: %s" % " and ".join(done.files) + (
        " (%s)" % count_text(done.files["config"]) if "config" in done.files else "")
          + (", and the %s script" % COMMAND if with_tool else ""))
    if has_keys(done.files):
        print(yellow("It contains access keys and is NOT encrypted. Keep it somewhere private."))
    print(yellow("Before you format this computer, copy the file to a USB drive or cloud storage."))
    print(dim("Login tokens are not included. After a restore, log in again."))
    return 0


def choose_backup():
    """Pick a backup that was found, or type a location."""
    backups, message = find_backups(), ""
    if not backups:
        message = yellow("No backup found in the usual folders. Give its location.")
    while True:
        rows = [[b.created, b.computer, count_text(b.files.get("config", b"")),
                 "yes" if has_keys(b.files) else "no", str(b.path)] for b in backups]
        rows.append(["Other location", "", "", "", "type or paste a file or folder path"])
        action, row = pick(bold("Choose a backup to restore"),
                           ["CREATED", "COMPUTER", "CONTENTS", "KEYS", "FILE"], rows, message=message)
        if action == "back":
            raise Cancelled
        if row < len(backups):
            return backups[row]
        try:
            with SCREEN.suspended():
                clear()
                print("Paste the path of a backup file, or of the folder it is in.")
                path = typed_path(ask("Location"))
            if not path.is_dir():
                return open_backup(path)
            backups = find_backups([path])
            message = "" if backups else yellow("No backup found in %s" % path)
        except Cancelled:
            message = ""
        except (ToolError, OSError) as exc:
            message = red(str(exc))


def add_missing(name, saved, current):
    """Return current plus the sections that only the backup has."""
    now, old = section_map(current, name), section_map(saved, name)
    for title, body in old.items():
        if title.startswith("sso-session ") and title in now and (
                norm_url(now[title].get("sso_start_url", "")) != norm_url(body.get("sso_start_url", ""))):
            raise ToolError("IDC '%s' has a different link in the backup and on this computer, so they cannot "
                            "be combined. Nothing was changed." % title.split(" ", 1)[1])
    if not set(old) - set(now):
        return current
    if saved.startswith(b"\xef\xbb\xbf"):
        saved = saved[3:]
    extra = remove_sections(saved, {tuple(section_words(x)) for x in parse_ini(current, name).sections()})
    updated = current + (b"\n" if current and not current.endswith(b"\n") else b"") + extra
    expected = dict(old)
    expected.update(now)
    if section_map(updated, name) != expected:
        raise ToolError("Could not combine %s safely, so nothing was changed." % name)
    return updated


def restore_plan(backup, merge):
    """Return [(name, path, new content, current content)] for the files that would change."""
    plan = []
    for name, path in (("credentials", credentials_path()), ("config", config_path())):
        if name in backup.files:
            current, new = read_optional(path), backup.files[name]
            if merge and current.strip():
                new = add_missing(name, new, current)
            if new != current:
                plan.append((name, path, new, current))
    return plan


def compare_profiles(backup):
    """Return profile names: (only in the backup, only on this computer, in both but different)."""
    def profiles(config, credentials):
        found = {}
        for name, raw in (("config", config), ("credentials", credentials)):
            for title, body in section_map(raw, name).items():
                words = title.split(" ", 1)
                if name == "credentials" or words[0] in ("profile", "default"):
                    found.setdefault(title if name == "credentials" else words[-1], {})[name] = body
        return found
    here = profiles(read_optional(config_path()), read_optional(credentials_path()))
    # A file that is not in the backup is never touched, so compare it as unchanged.
    saved = profiles(backup.files.get("config", read_optional(config_path())),
                     backup.files.get("credentials", read_optional(credentials_path())))
    return (sorted(set(saved) - set(here)), sorted(set(here) - set(saved)),
            sorted(n for n in set(saved) & set(here) if saved[n] != here[n]))


def short_names(names):
    return ", ".join(names[:5]) + (" and %d more" % (len(names) - 5) if len(names) > 5 else "")


def choose_restore(backup):
    """Ask how to restore when this computer already has a config. Returns True for merge."""
    now = read_optional(config_path())
    lines = [bold("Restore this backup?"), "", "  Backup:         %s  (%s, from %s)" % (
        count_text(backup.files.get("config", b"")), backup.created, backup.computer),
             "  This computer:  %s" % count_text(now), "",
             dim("  The current files are backed up first.")]
    new, only_here, differ = compare_profiles(backup)
    if only_here:
        lines.insert(4, "  Only here:      " + short_names(only_here))
    if differ:
        lines.insert(4, "  Different:      " + short_names(differ))
    action, row = pick("\n".join(lines), None, [
        ["Cancel", "change nothing"],
        ["Add missing", "add %d profile(s); everything already here stays the same" % len(new)],
        ["Replace", "same as the backup: add %d, overwrite %d, REMOVE %d" % (len(new), len(differ), len(only_here))]])
    if action != "open" or row == 0:
        raise Cancelled
    return row == 1


def cmd_restore(args):
    if not args.file and not interactive():
        raise ToolError("Give the backup file, for example: %s restore FILE" % COMMAND)
    with SCREEN:
        if args.file:
            path = typed_path(args.file)
            found = find_backups([path]) if path.is_dir() else [open_backup(path)]
            if not found:
                raise ToolError("No backup found in %s" % path)
            backup = found[0]  # the newest one in a folder
        else:
            backup = choose_backup()
        merge = args.merge
        existing = any(read_optional(p).strip() for p in (config_path(), credentials_path()))
        if existing and not (args.merge or args.replace):
            if not interactive():
                raise ToolError("This computer already has an AWS config. Add --merge or --replace.")
            merge = choose_restore(backup)
    print("Backup: %s" % backup.path)
    differ = compare_profiles(backup)[2] if merge else []
    plan = restore_plan(backup, merge)
    if differ:
        print(yellow("Already here with other settings, so left as they are: " + short_names(differ)))
    if not plan:
        print(green("Nothing to restore: every profile in the backup is already here."))
        return 0
    for name, path, new, current in plan:
        saved = write_config(new, current) if name == "config" else replace_file(path, new, current)
        print(green("Restored %s" % path) + (dim("  Previous file: %s" % saved.name) if saved else ""))
    print("Now here: %s" % count_text(read_optional(config_path())))
    print("Next, log in again: %s renew" % COMMAND)
    return 0


def windows_path(folder, remove=False, key_name="Environment"):
    """Add a folder to, or remove it from, the user's PATH. Returns True when it changed."""
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key_name, 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
        try:
            value, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            value, kind = "", winreg.REG_EXPAND_SZ
        same = [x for x in value.split(";") if x and os.path.normcase(os.path.expandvars(x).rstrip("\\/"))
                == os.path.normcase(folder)]
        if bool(same) != remove:
            return False
        if remove:
            value = ";".join(x for x in value.split(";") if x not in same)
        else:
            value = (value.rstrip(";") + ";" if value else "") + folder
        winreg.SetValueEx(key, "Path", 0, kind, value)
    if key_name == "Environment":  # tell Explorer, so newly opened terminals see the change
        import ctypes
        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x1A, 0, "Environment", 2, 3000, None)
    return True


def install_windows(remove):
    folder = os.path.dirname(os.path.abspath(__file__))
    cmd, shell = os.path.join(folder, COMMAND + ".cmd"), os.path.join(folder, COMMAND)
    if remove:
        for path in (cmd, shell):
            if os.path.exists(path):
                os.unlink(path)
        return windows_path(folder, remove=True), folder
    script = os.path.basename(__file__)
    with open(cmd, "w", encoding="mbcs", newline="\r\n") as handle:
        handle.write('@echo off\nsetlocal\nset "PY=%s"\nif not exist "%%PY%%" set "PY=python"\n'
                     '"%%PY%%" "%%~dp0%s" %%*\n'
                     % (sys.executable, script))
    with open(shell, "w", encoding="utf-8", newline="\n") as handle:  # for Git Bash
        handle.write('#!/bin/sh\nPY=%s\n[ -x "$PY" ] || PY=python\nexec "$PY" "$(dirname "$0")/%s" "$@"\n'
                     % (shlex.quote(sys.executable.replace("\\", "/")), script))
    return windows_path(folder), folder


def install_unix(remove):
    folder = Path("~/.local/bin").expanduser()
    link = folder / COMMAND
    if remove:
        if link.exists():
            link.unlink()
        return False, str(folder)
    folder.mkdir(parents=True, exist_ok=True)
    link.write_text('#!/bin/sh\nPY=%s\n[ -x "$PY" ] || PY=python3\nexec "$PY" %s "$@"\n' % (
        shlex.quote(sys.executable), shlex.quote(os.path.abspath(__file__))), encoding="utf-8")
    link.chmod(0o755)
    if str(folder) in os.environ.get("PATH", "").split(os.pathsep):
        return False, str(folder)
    rc = Path("~/.zshrc" if os.environ.get("SHELL", "").endswith("zsh") else "~/.bashrc").expanduser()
    line = 'export PATH="$HOME/.local/bin:$PATH"  # added by awsprofiles.py'
    if rc.exists() and line in rc.read_text(encoding="utf-8", errors="replace"):
        return False, str(folder)
    with rc.open("a", encoding="utf-8") as handle:
        handle.write("\n" + line + "\n")
    return True, str(folder)


def cmd_install(args):
    remove = getattr(args, "remove", False)
    changed, folder = (install_windows if os.name == "nt" else install_unix)(remove)
    if remove:
        print(green("Removed the '%s' command." % COMMAND))
        return 0
    print(green("The '%s' command is ready." % COMMAND))
    print("%s %s" % ("Added to PATH:" if changed else "Already on PATH:", folder))
    print("Open a new terminal and run: %s" % bold(COMMAND))
    if changed:
        print(dim("In VS Code, close and reopen the whole window first."))
    return 0


# ---------- command line ----------

def build_parser():
    parser = argparse.ArgumentParser(description="Create and browse AWS profiles from IAM Identity Center (IDC).")
    sub = parser.add_subparsers(dest="command")
    add = sub.add_parser("add", help="create or sync profiles from an IDC")
    add.add_argument("--session", help="session name, for example mycompany")
    add.add_argument("--url", help="IDC link")
    add.add_argument("--region", help="IDC region (default: from the link, or %s)" % DEFAULT_REGION)
    add.add_argument("--profile-region", help="region for the profiles, if different from the IDC region")
    add.add_argument("--dry-run", action="store_true", help="show the plan, write nothing")
    add.add_argument("--yes", action="store_true", help="ask nothing; accounts without admin are skipped")
    add.add_argument("--device-code", action="store_true", help="log in with a code (automatic over SSH)")
    add.set_defaults(func=cmd_add)
    lst = sub.add_parser("list", help="show profiles in groups")
    lst.add_argument("text", nargs="?", help="filter by name, account ID, permission or region")
    lst.add_argument("--group", help="one group only, for example mycompany")
    lst.add_argument("--check", action="store_true", help="test every profile against AWS")
    lst.add_argument("--json", action="store_true", help="JSON output")
    lst.set_defaults(func=cmd_list)
    sub.add_parser("explore", help="interactive explorer").set_defaults(func=cmd_explore)
    renew = sub.add_parser("renew", help="renew SSO tokens")
    renew.add_argument("session", nargs="*", help="session names (default: choose from a list)")
    renew.add_argument("--all", action="store_true", help="renew every session")
    renew.add_argument("--no-browser", action="store_true", help="silent renewal only, never open a login")
    renew.add_argument("--device-code", action="store_true", help="log in with a code (automatic over SSH)")
    renew.set_defaults(func=cmd_renew)
    delete = sub.add_parser("delete", help="delete profiles, or a whole IDC")
    delete.add_argument("name", nargs="*", help="profile names")
    delete.add_argument("--group", help="delete this IDC session and all its profiles")
    delete.add_argument("--yes", action="store_true", help="delete without asking")
    delete.set_defaults(func=cmd_delete)
    edit = sub.add_parser("edit", help="change a profile's name or region")
    edit.add_argument("profile", help="current profile name")
    edit.add_argument("--name", help="new name")
    edit.add_argument("--region", help="new region")
    edit.set_defaults(func=cmd_edit)
    backup = sub.add_parser("backup", help="save the AWS config to one zip file")
    backup.add_argument("place", nargs="?", help="folder or .zip file name (default: 'backups' next to this script)")
    backup.add_argument("--with-tool", action="store_true", help="also store this script and a short guide")
    backup.add_argument("--no-keys", action="store_true", help="leave out the credentials file")
    backup.add_argument("--yes", action="store_true", help="ask nothing, use the default folder")
    backup.set_defaults(func=cmd_backup)
    restore = sub.add_parser("restore", help="restore the AWS config from a backup")
    restore.add_argument("file", nargs="?", help="backup file or its folder (default: choose from a list)")
    how = restore.add_mutually_exclusive_group()
    how.add_argument("--merge", action="store_true", help="keep the current config, add only what is missing")
    how.add_argument("--replace", action="store_true", help="make the config exactly like the backup")
    restore.set_defaults(func=cmd_restore)
    install = sub.add_parser("install", help="set up the short command: " + COMMAND)
    install.add_argument("--remove", action="store_true", help="remove the short command again")
    install.set_defaults(func=cmd_install)
    return parser


def menu(parser):
    items = [["Explorer", "browse groups and profiles"], ["All profiles", "one list, with search"],
             ["Add / sync", "create profiles from an IDC"],
             ["Renew tokens", "log in again, without browser if possible"],
             ["Backup", "save the AWS config to a file, for example before a format"],
             ["Restore", "bring the AWS config back from a backup"],
             ["Set up " + COMMAND, "open this tool from any terminal by typing " + COMMAND]]
    state = new_state()
    with SCREEN:
        while True:
            action, row = pick(bold(cyan("AWS Profile Tool")), None, items, state=state)
            if action == "back":
                return 0
            if row == 0:
                cmd_explore()
            elif row == 1:
                profiles_screen()
            else:
                with SCREEN.suspended():
                    clear()
                    args = parser.parse_args([{2: "add", 3: "renew", 4: "backup", 5: "restore", 6: "install"}[row]])
                    try:
                        args.func(args)
                    except Cancelled:
                        continue
                    except (ToolError, OSError) as exc:
                        print(red("\nError: %s" % exc))
                    pause()


def main(argv=None):
    setup_terminal()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args) if args.command else menu(parser)
    except Quit:
        return 0
    except Cancelled:
        print("Cancelled. Config not changed.")
        return 130
    except ToolError as exc:
        print(red("\nError: %s" % exc), file=sys.stderr)
        return 1
    except OSError as exc:
        print(red("\nFile error: %s" % exc), file=sys.stderr)
        print("If another program has the config open, close it and try again.", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
