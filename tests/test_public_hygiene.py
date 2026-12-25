"""Keep private machine settings and credentials out of the public tree."""
import getpass
import hashlib
import os
import re
import socket
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import pwd
except ImportError:
    pwd = None


ROOT = Path(__file__).resolve().parents[1]
STACK_SHA256 = "2e1f1600c895ce252bdb16cb7651dbfec63028877d603db2d13a51a07ec6018d"
PRIVATE_DIGESTS = {
    "15e03e6b8501b042dcedc456439880c5bd7c879f8c6434779ced9c2116c3ced7",
    "90ada512bbf0cbbffa37dbe29e42a0045ac41180b74029e8c54df12861a03d1e",
    "b513770b131e29095f4ce372e7f1966facc1d54d6d8079e64629256325bd57af",
    "f0b488f0988f015120493f04adb892c24906fc172d451397c9c24cff8cf1a41c",
    "a7e5c687db98cfe1ffa56a559e2e545fdc1cf887ae6dcbc21beab948803e6133",
    "86153b9f3abfaa3b3d0affce3b317aac9cab33253fc8f290c784c52669477816",
    "6f649b1e879ffa2a7889c8f0bfa1f72e009a825447d15f588a9ba989353e1f8d",
}
GENERIC_NAMES = {
    "runner", "ubuntu", "root", "admin", "user", "test", "home", "default",
    "localhost", "github", "actions", "desktop", "laptop", "local", "localdomain",
    "lan", "macbook", "workstation", "server",
}
WORDS = re.compile(r"[^\W_]+")
PATTERNS = {
    "github-token": re.compile(r"ghp_[A-Za-z0-9]{36}"),
    "github-pat": re.compile(r"github_pat_[A-Za-z0-9_]{22,}"),
    "api-key": re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
    "aws-key": re.compile(r"AKIA[0-9A-Z]{16}"),
    "google-key": re.compile(r"AIza[0-9A-Za-z_-]{35}"),
    "tailscale-host": re.compile(r"[\w-]+\.ts\.net\b", re.I),
    "tailscale-ula": re.compile(r"\bfd7a:115c:a1e0:(?=[:0-9a-f])", re.I),
}
IPV4 = re.compile(r"(?<![\d.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?!\d|\.\d)")
STUDIO_FIXTURES = {
    "tests/test_studio.py",
    "studio/hermes-plugin/desktop/tests/gitradar-studio.integration.test.tsx",
}


def private_identifiers():
    hosts = (socket.gethostname(), os.environ.get("HOSTNAME", ""), os.environ.get("COMPUTERNAME", ""))
    values = [Path.home().name]
    values.extend(os.environ.get(key, "") for key in ("USER", "LOGNAME", "USERNAME"))
    values.extend(os.environ.get("GITRADAR_PRIVATE_ALIASES", "").split(","))
    try:
        values.append(getpass.getuser())
    except (KeyError, OSError):
        pass
    if pwd is not None:
        try:
            account = pwd.getpwuid(os.getuid())
            values.extend((account.pw_name, account.pw_gecos.partition(",")[0]))
        except (KeyError, OSError):
            pass
    identifiers = {word for value in values for word in WORDS.findall(value.lower())}
    for host in hosts:
        host = host.strip().lower()
        identifiers.update((host, host.partition(".")[0]))
    return {name for name in identifiers if len(name) >= 4 and name not in GENERIC_NAMES}


def violations(path, text, identifiers, digests=PRIVATE_DIGESTS):
    folded = text.lower()
    words = set(WORDS.findall(folded))
    # Keep compound hosts intact so shared labels and suffixes never become private words.
    host_match = any(re.search(rf"(?:^|[\W_]){re.escape(name)}(?=$|[\W_])", folded)
                     for name in identifiers if not name.isalnum() and name in folded)
    if host_match or words & identifiers or any(hashlib.sha256(word.encode()).hexdigest() in digests for word in words):
        yield "private-identifier"
    for rule, pattern in PATTERNS.items():
        if pattern.search(text):
            yield rule
    for match in IPV4.finditer(text):
        address = tuple(map(int, match.groups()))
        if max(address) > 255 or (address == (10, 0, 0, 5) and path in STUDIO_FIXTURES):
            continue
        first, second = address[:2]
        if first == 100 and 64 <= second <= 127:
            yield "tailscale-cgnat"
        if first == 10 or (first == 172 and 16 <= second <= 31) or address[:2] == (192, 168):
            yield "private-ipv4"


def git_files(*args):
    # A worktree created by Windows Git records its gitdir in drive-letter syntax.
    git = ["git"]
    marker = ROOT / ".git"
    if os.name == "posix" and marker.is_file():
        gitdir = marker.read_text(encoding="utf-8").strip().removeprefix("gitdir: ")
        if re.match(r"^[A-Za-z]:[\\/]", gitdir):
            translated = subprocess.check_output(["wslpath", "-u", gitdir], text=True).strip()
            git.extend(["--git-dir", translated, "--work-tree", str(ROOT)])
    listing = subprocess.check_output([*git, "ls-files", "-z", *args], cwd=ROOT)
    return [os.fsdecode(name) for name in listing.split(b"\0") if name]


def read_tracked(name):
    """Return file bytes or link text, without traversing a linked parent."""
    path = ROOT
    for part in Path(name).parts:
        path /= part
        if os.path.islink(path):
            return os.readlink(path)
    return path.read_bytes()


def tracked_failures(name, identifiers):
    path_rules = set(violations(name, name, identifiers))
    # The filename itself can contain the credential that triggered the rule.
    label = "<redacted>" if path_rules else name
    for rule in path_rules:
        yield f"{label}:{rule}"
    try:
        data = read_tracked(name)
    except OSError:
        yield f"{label}:unreadable"
        return
    if isinstance(data, str):
        text = data
    elif data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16", errors="replace")
    elif b"\0" in data:
        return
    else:
        text = data.decode("utf-8", errors="replace")
    for rule in violations(name, text, identifiers):
        yield f"{label}:{rule}"


class PublicHygieneTests(unittest.TestCase):
    def test_public_stack_is_unchanged(self):
        data = read_tracked("config/stack.json")
        if not isinstance(data, bytes) or hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest() != STACK_SHA256:
            self.fail("config/stack.json:canonical-digest")

    def test_tracked_files(self):
        identifiers = private_identifiers()
        failures = set()
        for name in git_files():
            failures.update(tracked_failures(name, identifiers))
        if failures:
            self.fail("\n".join(sorted(failures)))

    def test_no_unignored_config(self):
        names = git_files("--others", "--exclude-standard", "--", "config/")
        if names:
            identifiers = private_identifiers()
            labels = ["<redacted>" if any(violations(name, name, identifiers)) else name for name in names]
            self.fail("\n".join(f"{label}:untracked-config" for label in labels))


class ScannerTests(unittest.TestCase):
    def test_compound_hosts_do_not_flag_generic_words(self):
        desktop = "DESKTOP-" + "1234"
        host = "my" + "host"
        with (patch.object(socket, "gethostname", return_value=desktop),
              patch.dict(os.environ, HOSTNAME=host + ".local", COMPUTERNAME=desktop)):
            identifiers = private_identifiers()
        self.assertTrue({desktop.lower(), host, host + ".local"} <= identifiers)
        self.assertFalse(list(violations("example", "desktop local 1234", identifiers)))
        for sample in (host, desktop.lower(), host + ".local"):
            self.assertEqual(list(violations("example", sample, identifiers)), ["private-identifier"])

    def test_sensitive_path_is_scanned_and_redacted_even_for_binary_files(self):
        name = "docs/ghp_" + "Z" * 36 + ".bin"
        with patch.object(Path, "read_bytes", return_value=b"\0"):
            self.assertEqual(list(tracked_failures(name, set())), ["<redacted>:github-token"])

    def test_link_target_is_scanned_without_opening_it(self):
        target = "../ghp_" + "Z" * 36
        with (patch.object(os.path, "islink", return_value=True),
              patch.object(os, "readlink", return_value=target),
              patch.object(Path, "read_bytes", side_effect=AssertionError("followed link"))):
            self.assertEqual(list(tracked_failures("link", set())), ["link:github-token"])

    def test_utf16_byte_order_marks_precede_binary_detection(self):
        marker = "ghp_" + "Z" * 36
        for encoding in ("utf-16-le", "utf-16-be"):
            data = ("\ufeff" + marker).encode(encoding)
            with patch.object(Path, "read_bytes", return_value=data):
                self.assertEqual(list(tracked_failures("sample", set())), ["sample:github-token"])

    def test_credentials_and_private_networks(self):
        samples = {
            "github-token": "ghp_" + "Z" * 36,
            "github-pat": "github_pat_" + "A_" * 11,
            "api-key": "sk-" + "B" * 20,
            "aws-key": "AKIA" + "0" * 16,
            "google-key": "AIza" + "c" * 35,
            "tailscale-host": ".".join(("example", "ts", "net")),
            "tailscale-ula": ":".join(("fd7a", "115c", "a1e0", "", "1")),
        }
        for rule, sample in samples.items():
            with self.subTest(rule=rule):
                self.assertEqual(list(violations("example", sample, set())), [rule])

    def test_address_ranges_and_exact_fixture_exception(self):
        fixture = ".".join(("10", "0", "0", "5"))
        for prefix in ((10, 0), (172, 16), (172, 31), (192, 168), (100, 64), (100, 127)):
            rule = "tailscale-cgnat" if prefix[0] == 100 else "private-ipv4"
            address = ".".join(map(str, (*prefix, 0, 5)))
            self.assertEqual(list(violations("example", address, set())), [rule])
        for path in STUDIO_FIXTURES:
            self.assertFalse(list(violations(path, fixture, set())))
            self.assertEqual(list(violations(path, fixture + "1", set())), ["private-ipv4"])

    def test_whole_tokens_and_private_digests(self):
        alias = "sample" + "alias"
        with patch.dict(os.environ, GITRADAR_PRIVATE_ALIASES="runner,abc," + alias):
            identifiers = private_identifiers()
        self.assertTrue(alias in identifiers and not identifiers.intersection({"runner", "abc"}))
        for folder in ("C:/Users/", "/home/"):
            text = folder + alias.upper() + "/file"
            self.assertEqual(list(violations("example", text, identifiers)), ["private-identifier"])
            digest = hashlib.sha256(alias.encode()).hexdigest()
            self.assertEqual(list(violations("example", text, set(), {digest})), ["private-identifier"])
        self.assertFalse(list(violations("example", alias + "suffix", identifiers)))

    def test_safe_examples(self):
        text = "task-timer task-" + "a" * 25 + " 192.0.2.1 127.0.0.1 0.0.0.0 198.51.100.2 203.0.113.3"
        self.assertFalse(list(violations("example", text, set())))
