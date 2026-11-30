#!/usr/bin/env python3
"""
Reviews community plugin submissions for the Morpheus Community Plugins site.

Run by the workflows in .github/workflows:

  scan --issue N                    run the automated checks and post the report on the issue
  approve --issue N --sender LOGIN  re-verify the reviewed release and add it to plugins.json
  finish --issue N                  comment, close the issue and request a Pages build
  reject --issue N                  comment and close the issue
  check-updates                     open review issues for new releases of listed plugins

Nothing downloaded from a submitted repository is ever built or executed. The checks only
read files: the release jar, the source at the release tag, and the icon (which is
re-encoded as a fresh PNG before it's published).

The automated checks are there to help the reviewer. They can't prove a plugin is safe;
a maintainer still reads the code before approving.
"""

import argparse
import base64
import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile

API = "https://api.github.com"
REPO = os.environ.get("GITHUB_REPOSITORY", "")
TOKEN = os.environ.get("GITHUB_TOKEN", "")

SITE_FILE = "plugins.json"
ICON_DIR = "icons"
BOT = "github-actions[bot]"
MARKER = "plugin-review"

MAX_JAR = 100 * 1024 * 1024          # release jar download
MAX_UNZIPPED = 600 * 1024 * 1024     # total uncompressed size of the jar
MAX_ICON = 1024 * 1024               # icon download
MAX_TEXT_FILE = 2 * 1024 * 1024      # source files larger than this aren't scanned
MAX_FINDINGS = 12                    # locations listed per finding

LABELS = {
    "plugin-submission": ("1d76db", "A new plugin submitted for the site"),
    "plugin-update": ("5319e7", "A new release of a listed plugin"),
    "pending-review": ("fbca04", "Automated checks passed; waiting for a maintainer"),
    "checks-failed": ("d93f0b", "Automated checks failed; the submitter needs to fix something"),
    "approved": ("0e8a16", "Maintainer approved: publishes the plugin to the site"),
    "rejected": ("b60205", "Maintainer rejected the submission"),
}


# --------------------------------------------------------------------------- GitHub API

class HTTPError(Exception):
    def __init__(self, status, message):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


class TooLarge(Exception):
    pass


def http(url, data=None, method=None, accept="application/vnd.github+json", limit=None):
    headers = {"User-Agent": "morpheus-plugin-review", "Accept": accept}
    # The token is only ever sent to the GitHub API, never to download hosts.
    if TOKEN and url.startswith(API + "/"):
        headers["Authorization"] = f"Bearer {TOKEN}"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            if limit is None:
                return r.read()
            buf = r.read(limit + 1)
            if len(buf) > limit:
                raise TooLarge(url)
            return buf
    except urllib.error.HTTPError as e:
        raise HTTPError(e.code, e.read()[:300].decode("utf-8", "replace")) from None


def api(path, method="GET", data=None):
    raw = http(API + path, data=data, method=method)
    return json.loads(raw) if raw else None


def api_or_none(path):
    try:
        return api(path)
    except HTTPError as e:
        if e.status == 404:
            return None
        raise


def ensure_labels():
    for name, (color, desc) in LABELS.items():
        try:
            api(f"/repos/{REPO}/labels", "POST", {"name": name, "color": color, "description": desc})
        except HTTPError as e:
            if e.status != 422:  # 422: already exists
                raise


def set_labels(issue_no, add=(), remove=()):
    for name in remove:
        try:
            api(f"/repos/{REPO}/issues/{issue_no}/labels/{urllib.parse.quote(name)}", "DELETE")
        except HTTPError as e:
            if e.status != 404:
                raise
    if add:
        api(f"/repos/{REPO}/issues/{issue_no}/labels", "POST", {"labels": list(add)})


def comment(issue_no, body):
    api(f"/repos/{REPO}/issues/{issue_no}/comments", "POST", {"body": body})


def bot_comments(issue_no):
    out, page = [], 1
    while True:
        batch = api(f"/repos/{REPO}/issues/{issue_no}/comments?per_page=100&page={page}")
        out += [c for c in batch if c["user"]["login"] == BOT]
        if len(batch) < 100:
            return out
        page += 1


def upsert_report(issue_no, body):
    """Replaces the previous report comment, so the issue always shows the latest results."""
    for c in bot_comments(issue_no):
        if f"<!-- {MARKER}:" in c["body"]:
            api(f"/repos/{REPO}/issues/comments/{c['id']}", "PATCH", {"body": body})
            return
    comment(issue_no, body)


def latest_review(issue_no):
    """The results of the last check, read from the bot's own comment."""
    for c in reversed(bot_comments(issue_no)):
        m = re.search(rf"<!-- {MARKER}:([A-Za-z0-9+/=]+) -->", c["body"])
        if m:
            return json.loads(base64.b64decode(m.group(1)))
    return None


# --------------------------------------------------------------------------- issue form

FORM_FIELDS = {
    "GitHub repository": "repo",
    "Plugin name": "name",
    "Description": "description",
    "Tags": "tags",
    "Icon URL": "icon",
}

REPO_RE = re.compile(r"^https?://(?:www\.)?github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9._-]{1,100}?)(?:\.git)?/?$")
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,24}$")


def parse_form(body):
    out = {}
    parts = re.split(r"^###\s+(.+?)\s*$", body or "", flags=re.M)
    for i in range(1, len(parts) - 1, 2):
        key = FORM_FIELDS.get(parts[i].strip())
        if key:
            value = parts[i + 1].strip()
            out[key] = "" if value == "_No response_" else value
    return out


def form_body(fields):
    """Builds an issue body in the same layout GitHub uses for the form."""
    lines = []
    for label, key in FORM_FIELDS.items():
        lines += [f"### {label}", "", fields.get(key) or "_No response_", ""]
    return "\n".join(lines)


def clean_text(s, limit):
    s = re.sub(r"[\x00-\x1f\x7f]", " ", s or "")
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def validate_fields(raw):
    errors, f = [], {}
    m = REPO_RE.match((raw.get("repo") or "").strip())
    if not m:
        errors.append("**GitHub repository** must look like `https://github.com/owner/repo`.")
    else:
        f["owner"], f["repo"] = m.group(1), m.group(2)
    f["name"] = clean_text(raw.get("name"), 60)
    if not f["name"]:
        errors.append("**Plugin name** is required.")
    f["description"] = clean_text(raw.get("description"), 200)
    if not f["description"]:
        errors.append("**Description** is required.")
    tags = [t.strip().lower() for t in (raw.get("tags") or "").split(",") if t.strip()]
    bad = [t for t in tags if not TAG_RE.match(t)]
    if bad:
        errors.append("**Tags** can only use lowercase letters, numbers and dashes (up to 25 characters each): "
                      + ", ".join(f"`{md(t)}`" for t in bad[:5]))
    if len(tags) > 8:
        errors.append("Use at most 8 **Tags**.")
    f["tags"] = [t for t in tags if TAG_RE.match(t)][:8]
    icon = (raw.get("icon") or "").strip()
    if icon and not icon.lower().startswith("https://"):
        errors.append("**Icon URL** must start with `https://`.")
    f["icon"] = icon
    return f, errors


# --------------------------------------------------------------------------- report

class Report:
    """Collects results. Levels: pass, info, warn, fail."""

    ICONS = {"pass": "✅", "info": "ℹ️", "warn": "⚠️", "fail": "❌"}

    def __init__(self):
        self.checks = []    # (level, title, detail)
        self.findings = []  # (level, title, explanation, [locations])

    def check(self, level, title, detail=""):
        self.checks.append((level, title, detail))

    def finding(self, level, title, explanation, locations):
        if locations:
            self.findings.append((level, title, explanation, locations))

    @property
    def failed(self):
        return any(c[0] == "fail" for c in self.checks)


def md(s):
    """Makes untrusted text safe to show in a comment: no mentions, no breaking out of code spans or tables."""
    s = str(s).replace("`", "'").replace("|", "\\|").replace("\r", "").replace("\n", " ")
    s = s.replace("@", "@\u200b").replace("<", "&lt;")
    return s


def render(rep, review):
    warnings = sum(1 for c in rep.checks if c[0] == "warn") + sum(1 for f in rep.findings if f[0] == "warn")
    if rep.failed:
        status = "❌ Failed"
    elif warnings:
        status = f"✅ Passed, with ⚠️ {warnings} item(s) the reviewer must check"
    else:
        status = "✅ Passed: waiting for a maintainer to review"
    out = [f"## Automated checks: {status}", ""]
    if review.get("repo_url"):
        rel = review.get("tag") or "no release"
        out += [f"**Repository:** {review['repo_url']} · **Release checked:** `{md(rel)}`"
                + (f" · **File:** `{md(review['asset_name'])}`" if review.get("asset_name") else ""), ""]
        if review.get("sha256"):
            out += [f"SHA-256 of the checked file: `{review['sha256']}`", ""]
        if review.get("compare_url"):
            out += [f"**Changes since the listed version:** {review['compare_url']}", ""]

    out += ["| | Check | Result |", "|---|---|---|"]
    for level, title, detail in rep.checks:
        out.append(f"| {Report.ICONS[level]} | {title} | {md(detail)} |")
    out.append("")

    if rep.failed:
        out += ["**Please fix the ❌ items above, then edit this issue to run the checks again.**", ""]

    if rep.findings:
        out += ["### Code for the reviewer to look at",
                "These patterns aren't necessarily bad, but each one should be explained by what the plugin does.", ""]
        for level, title, explanation, locs in sorted(rep.findings, key=lambda f: f[0] != "warn"):
            more = f" (showing {MAX_FINDINGS} of {len(locs)})" if len(locs) > MAX_FINDINGS else ""
            out.append(f"<details><summary>{Report.ICONS[level]} <b>{title}</b>: {len(locs)} found{more}</summary>\n")
            out.append(explanation + "\n")
            for loc in locs[:MAX_FINDINGS]:
                out.append(f"- `{md(loc)}`")
            out.append("\n</details>\n")

    if not rep.failed:
        out += [
            "### Reviewer checklist",
            "- [ ] Every ⚠️ item above is explained by what the plugin does.",
            "- [ ] The external addresses the code contacts are expected.",
            "- [ ] Skimmed the plugin class, any controllers or endpoints it registers, and anything that handles credentials.",
            "- [ ] The jar matches the source: no unexplained packages, and build provenance verified if available.",
            "- [ ] The author's account and repository look genuine.",
            "- [ ] Optional: installed it on a test Morpheus appliance.",
            "",
            "**Maintainers:** add the `approved` label to publish this exact file to the site, or `rejected` to close it.",
            "",
        ]
    out.append("<sub>These automated checks help the reviewer but can't prove a plugin is safe. "
               "Nothing from the repository was built or run.</sub>")
    out.append("")
    payload = base64.b64encode(json.dumps(review, separators=(",", ":")).encode()).decode()
    out.append(f"<!-- {MARKER}:{payload} -->")
    return "\n".join(out)


# --------------------------------------------------------------------------- source checks

TEXT_EXT = {".groovy", ".java", ".kt", ".kts", ".gradle", ".js", ".mjs", ".ts", ".hbs", ".html", ".htm",
            ".sh", ".bash", ".ps1", ".psm1", ".bat", ".cmd", ".py", ".rb", ".properties", ".yml", ".yaml",
            ".json", ".xml", ".vm", ".gsp", ".jsp"}
CODE_EXT = TEXT_EXT - {".properties", ".yml", ".yaml", ".json", ".xml"}
BUILD_EXT = {".gradle", ".kts", ".sh", ".bash", ".ps1", ".psm1", ".bat", ".cmd", ".py"}
BINARY_EXT = {".jar", ".war", ".class", ".exe", ".dll", ".so", ".dylib", ".jnilib", ".bin", ".msi", ".zip", ".tar", ".gz", ".7z"}

# (level, title, explanation, regex, file extensions it applies to)
SOURCE_PATTERNS = [
    ("warn", "Runs operating-system commands",
     "The plugin can run programs on the Morpheus appliance. Check exactly what is run and where its arguments come from.",
     r"Runtime\s*\.\s*getRuntime\s*\(\s*\)\s*\.\s*exec|\bProcessBuilder\b|[\"'\]]\s*\.\s*execute\s*\(|\bProcess\.start\b|child_process|subprocess\.|os\.system",
     CODE_EXT),
    ("warn", "Loads or evaluates code at runtime",
     "Code that isn't in the repository could be fetched and run later. Check what is evaluated and where it comes from.",
     r"\bGroovyShell\b|\bGroovyClassLoader\b|\bScriptEngine(Manager)?\b|\bEval\s*\.\s*(me|x|xy|xyz)\s*\(|\bURLClassLoader\b|\bdefineClass\s*\(|\bnew\s+Function\s*\(|\beval\s*\(",
     CODE_EXT),
    ("warn", "Decodes embedded or encoded data",
     "Encoding is sometimes used to hide what code does. Check what is decoded and what happens with it.",
     r"\bdecodeBase64\b|Base64\s*\.\s*(getDecoder|getMimeDecoder|decode)|DatatypeConverter\s*\.\s*parseBase64|\batob\s*\(|[\"'][A-Za-z0-9+/]{200,}={0,2}[\"']",
     CODE_EXT),
    ("warn", "Low-level JVM or reflection tricks",
     "Can bypass Java's normal access rules. Rarely needed by a plugin.",
     r"sun\.misc\.Unsafe|jdk\.internal|\bsetAccessible\s*\(\s*true|privateLookupIn",
     CODE_EXT),
    ("warn", "Opens raw network connections",
     "Plugins normally talk to APIs over HTTP. Raw sockets are unusual; check what is sent and to where.",
     r"\bnew\s+(Server|Datagram)?Socket\s*\(|\bSocketChannel\b|\bDatagramSocket\b",
     CODE_EXT),
    ("warn", "Stops the Java process",
     "Calling exit or halt would take down Morpheus itself.",
     r"\bSystem\s*\.\s*exit\s*\(|Runtime\s*\.\s*getRuntime\s*\(\s*\)\s*\.\s*halt",
     CODE_EXT),
    ("warn", "Reads or writes system files",
     "Check why the plugin touches these locations on the appliance.",
     r"[\"'](/etc/|/root|/home/|/var/opt/morpheus|/opt/morpheus|/tmp/|~/\.ssh|C:\\\\Windows)",
     CODE_EXT),
    ("warn", "Downloads or runs things in build or helper scripts",
     "Anyone who builds the plugin from source runs these. Check what is downloaded and run.",
     r"\b(curl|wget|Invoke-WebRequest|iwr|Invoke-Expression|iex|certutil|bitsadmin)\b|\.execute\s*\(",
     BUILD_EXT),
    ("info", "Reads environment variables or system properties",
     "Usually harmless. Check nothing sensitive is read and sent elsewhere.",
     r"\bSystem\s*\.\s*(getenv|getProperty)\s*\(",
     CODE_EXT),
    ("info", "Handles credentials",
     "Normal for integrations. Check credentials are only sent to the system they belong to.",
     r"\b(getPassword|password|accountCredential|privateKey|apiKey|secretKey|accessToken)\b",
     {".groovy", ".java", ".kt"}),
]

IP_RE = re.compile(r"(?<![\d.])((?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3})(?![\d.])")
URL_RE = re.compile(r"https?://([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
SAFE_IPS = {"0.0.0.0", "255.255.255.255"}
TEST_PATH_RE = re.compile(r"(^|/)(src/(test|integrationTest|testFixtures)/|tests?/)|(Spec|Test|Tests)\.(groovy|java|kt)$")


def is_public_ip(ip):
    a, b = (int(x) for x in ip.split(".")[:2])
    private = (a in (0, 10, 127, 255) or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168)
               or (a == 169 and b == 254) or (a == 100 and 64 <= b <= 127) or a >= 224)
    return not private
COMMON_HOSTS = ("github.com", "githubusercontent.com", "github.io", "morpheusdata.com", "hpe.com", "gradle.org",
                "apache.org", "maven.org", "w3.org", "json-schema.org", "groovy-lang.org", "oracle.com",
                "java.com", "openjdk.org", "example.com", "example.org", "localhost", "schemas.xmlsoap.org",
                "jfrog.io", "jitpack.io", "spdx.org", "opensource.org", "shields.io", "mozilla.org", "creativecommons.org")


def iter_text_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in filenames:
            path = os.path.join(dirpath, name)
            yield path, os.path.relpath(path, root).replace(os.sep, "/")


def scan_source(root, rep):
    """Pattern checks on the source at the release tag. Returns the packages declared in the source."""
    packages = set()
    hits = {p[1]: [] for p in SOURCE_PATTERNS}
    compiled = [(lvl, title, expl, re.compile(rx), exts) for lvl, title, expl, rx, exts in SOURCE_PATTERNS]
    ips, hosts, binaries, wrapper = [], {}, [], False
    files = 0

    test_hits = {}
    for path, rel in iter_text_files(root):
        ext = os.path.splitext(rel)[1].lower()
        if os.path.islink(path):
            continue
        if ext in BINARY_EXT:
            if rel.endswith("gradle/wrapper/gradle-wrapper.jar"):
                wrapper = True
            else:
                binaries.append(rel)
            continue
        if ext not in TEXT_EXT or os.path.getsize(path) > MAX_TEXT_FILE:
            continue
        files += 1
        is_test = bool(TEST_PATH_RE.search(rel))
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
        for no, line in enumerate(lines, 1):
            stripped = line.strip()
            if ext in {".groovy", ".java", ".kt"} and not is_test:
                m = re.match(r"package\s+([\w.]+)", stripped)
                if m:
                    packages.add(m.group(1))
            snippet = stripped[:140]
            for lvl, title, expl, rx, exts in compiled:
                if ext in exts and rx.search(line):
                    if is_test:
                        # Tests don't ship in the jar, but they do run when someone builds the plugin.
                        if lvl == "warn":
                            test_hits.setdefault(title, []).append(f"{rel}:{no}  {snippet}")
                    else:
                        hits[title].append(f"{rel}:{no}  {snippet}")
            if ext in CODE_EXT and not is_test:
                for ip in IP_RE.findall(line):
                    if ip not in SAFE_IPS and is_public_ip(ip) and not re.search(r"version", line, re.I):
                        ips.append(f"{rel}:{no}  {snippet}")
                for host in URL_RE.findall(line):
                    host = host.lower()
                    if not any(host == h or host.endswith("." + h) for h in COMMON_HOSTS) and not IP_RE.fullmatch(host):
                        hosts.setdefault(host, f"{rel}:{no}")

    rep.check("pass" if files else "warn", "Source code scanned",
              f"{files} files" if files else "No source files found at the release tag")
    for lvl, title, expl, _, _ in compiled:
        rep.finding(lvl, title, expl, hits[title])
    rep.finding("warn", "Hard-coded public IP addresses", "Check what each address is and why it's built in.", ips)
    for title, locs in test_hits.items():
        rep.finding("info", f"In test code: {title}",
                    "Test code isn't in the jar, but runs when someone builds the plugin from source with tests.", locs)
    rep.finding("info", "External addresses in the code",
                "Check each one is a service the plugin is meant to talk to.",
                [f"{h}  (first seen {where})" for h, where in sorted(hosts.items())])
    rep.finding("warn", "Binary files committed to the repository",
                "These can't be reviewed as source. Check why each is there.", binaries)
    if wrapper:
        rep.check("info", "Gradle wrapper jar", "Present (standard for Gradle projects)")
    return packages


# --------------------------------------------------------------------------- jar checks

# (level, title, explanation, byte strings that must all appear in a class, own-code-only)
def _utf8(s):
    """A string as it's stored in a class file's constant pool."""
    b = s.encode()
    return b"\x01" + len(b).to_bytes(2, "big") + b


JAR_PATTERNS = [
    ("Runs operating-system commands", [b"java/lang/ProcessBuilder"], False),
    ("Runs operating-system commands", [b"java/lang/Runtime", _utf8("exec")], False),
    ("Runs operating-system commands (Groovy `\"cmd\".execute()`)", [_utf8("execute"), b"java/lang/String"], True),
    ("Loads or evaluates code at runtime", [b"groovy/lang/GroovyShell"], False),
    ("Loads or evaluates code at runtime", [b"groovy/lang/GroovyClassLoader"], False),
    ("Loads or evaluates code at runtime", [b"javax/script/ScriptEngine"], False),
    ("Loads or evaluates code at runtime", [b"java/net/URLClassLoader"], False),
    ("Loads or evaluates code at runtime", [_utf8("defineClass")], False),
    ("Low-level JVM access", [b"sun/misc/Unsafe"], False),
    ("Opens raw network connections", [_utf8("java/net/Socket")], False),
    ("Opens raw network connections", [b"java/net/ServerSocket"], False),
    ("Opens raw network connections", [b"java/net/DatagramSocket"], False),
    ("Stops the Java process", [b"java/lang/System", _utf8("exit")], True),
    ("Stops the Java process", [b"java/lang/Runtime", _utf8("halt")], False),
]

LIBRARY_PREFIXES = ("com/morpheusdata/", "groovy/", "groovyjarjar", "org/codehaus/groovy/", "org/apache/",
                    "com/fasterxml/", "org/slf4j/", "io/reactivex/", "okhttp3/", "okio/", "kotlin/", "kotlinx/",
                    "com/google/", "org/json/", "org/yaml/", "javax/", "jakarta/", "net/minidev/", "com/jayway/",
                    "org/bouncycastle/", "io/kubernetes/", "org/jetbrains/", "org/intellij/", "com/squareup/",
                    "org/reactivestreams/", "ch/qos/logback/", "org/joda/", "org/springframework/", "io/netty/",
                    "org/glassfish/", "net/bytebuddy/", "org/objectweb/asm/", "org/checkerframework/",
                    "io/swagger/", "com/jcraft/", "org/eclipse/", "com/hierynomus/", "net/schmizz/",
                    "org/xml/", "org/w3c/", "com/thoughtworks/", "org/hamcrest/", "org/brotli/", "com/github/")


def parse_manifest(text):
    text = re.sub(r"\r?\n ", "", text)  # unfold continuation lines
    out = {}
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return out


def scan_jar(path, rep, source_packages):
    try:
        z = zipfile.ZipFile(path)
        infos = z.infolist()
    except (zipfile.BadZipFile, OSError) as e:
        rep.check("fail", "Release file is a valid jar", f"It isn't a valid jar/zip file ({e})")
        return None
    total = sum(i.file_size for i in infos)
    if total > MAX_UNZIPPED:
        rep.check("fail", "Release file is a valid jar", f"It unpacks to {total // 1048576} MB, which is too large")
        return None
    names = [i.filename for i in infos]
    unsafe = [n for n in names if n.startswith("/") or "\\" in n or ".." in n.split("/")]
    if unsafe:
        rep.check("fail", "Release file is a valid jar", f"Contains unsafe file paths: {', '.join(unsafe[:3])}")
        return None

    manifest = {}
    if "META-INF/MANIFEST.MF" in names:
        manifest = parse_manifest(z.read("META-INF/MANIFEST.MF").decode("utf-8", "replace"))
    plugin_class = manifest.get("Plugin-Class", "")
    if not plugin_class:
        rep.check("fail", "Morpheus plugin manifest", "META-INF/MANIFEST.MF has no Plugin-Class entry")
        return None
    if plugin_class.replace(".", "/") + ".class" not in names:
        rep.check("fail", "Morpheus plugin manifest", f"Plugin-Class {plugin_class} isn't in the jar")
        return None
    rep.check("pass", "Morpheus plugin manifest",
              f"Plugin-Class {plugin_class}" + (f", version {manifest['Plugin-Version']}" if manifest.get("Plugin-Version") else ""))

    nested = [n for n in names if os.path.splitext(n)[1].lower() in {".jar", ".war", ".zip"}]
    native = [n for n in names if os.path.splitext(n)[1].lower() in {".so", ".dll", ".dylib", ".jnilib", ".exe"}]
    scripts = [n for n in names if os.path.splitext(n)[1].lower() in {".sh", ".bat", ".ps1", ".cmd", ".py"}]
    rep.finding("warn", "Jars or archives inside the jar", "Code inside these isn't covered by the other checks.", nested)
    rep.finding("warn", "Native programs or libraries inside the jar", "These run outside Java. Check why they're needed.", native)
    rep.finding("warn", "Scripts inside the jar", "Check what these scripts do and when they're run.", scripts)

    # Which packages the jar's classes are in, compared with the source.
    own_prefixes = tuple(p.replace(".", "/") + "/" for p in source_packages)
    classes = [n for n in names if n.endswith(".class")]
    unknown = {}
    for n in classes:
        pkg = n.rsplit("/", 1)[0] + "/" if "/" in n else "(default package)/"
        if own_prefixes and pkg.startswith(own_prefixes):
            continue
        if pkg.startswith(LIBRARY_PREFIXES) or n.endswith("module-info.class") or n.startswith("META-INF/"):
            continue
        unknown[pkg] = unknown.get(pkg, 0) + 1
    if not source_packages:
        rep.check("warn", "Jar matches the source", "Couldn't compare: no Groovy/Java packages found in the source")
    elif unknown:
        rep.check("warn", "Jar matches the source", f"{len(unknown)} package(s) in the jar aren't in the source; see below")
        rep.finding("warn", "Code in the jar that isn't in the repository's source",
                    "Usually a bundled library that isn't on the known list. Check each is a real, expected library.",
                    [f"{p.rstrip('/').replace('/', '.')}  ({c} classes)" for p, c in sorted(unknown.items(), key=lambda x: -x[1])])
    else:
        rep.check("pass", "Jar matches the source", "Every class is from the source or a known library")

    own_hits, lib_hits = {}, {}
    for n in classes:
        data = z.read(n)
        own = bool(own_prefixes) and n.startswith(own_prefixes) or n.rsplit("/", 1)[0] + "/" in unknown
        for title, needles, own_only in JAR_PATTERNS:
            if own_only and not own:
                continue
            if all(b in data for b in needles):
                target = own_hits if own else lib_hits
                target.setdefault(title, set()).add(n[:-6].replace("/", "."))
    for title, found in own_hits.items():
        rep.finding("warn", f"Compiled code: {title}",
                    "Found in the plugin's own compiled classes. Match each class to its source and check the call.",
                    sorted(found))
    for title, found in lib_hits.items():
        rep.finding("info", f"Bundled libraries: {title}",
                    "Found in bundled library classes. Often expected (for example HTTP or SSH clients); check the library is one the plugin needs.",
                    sorted(found))
    return manifest


# --------------------------------------------------------------------------- other checks

def clamav(paths, rep):
    if not shutil.which("clamscan"):
        rep.check("warn", "Antivirus scan (ClamAV)", "Skipped: ClamAV isn't installed")
        return
    p = subprocess.run(["clamscan", "-r", "--infected", "--no-summary", "--max-filesize=200M",
                        "--max-scansize=800M", *paths], capture_output=True, text=True, timeout=900)
    if p.returncode == 0:
        rep.check("pass", "Antivirus scan (ClamAV)", "Nothing found")
    elif p.returncode == 1:
        found = "; ".join(line.split("/")[-1] for line in p.stdout.splitlines()[:5])
        rep.check("fail", "Antivirus scan (ClamAV)", f"Detected: {found}")
    else:
        rep.check("warn", "Antivirus scan (ClamAV)", f"Couldn't run: {(p.stderr or p.stdout).strip()[:150]}")


def provenance(jar, owner, repo, rep):
    if not shutil.which("gh"):
        rep.check("info", "Build provenance", "Not checked: GitHub CLI isn't installed")
        return
    p = subprocess.run(["gh", "attestation", "verify", jar, "--repo", f"{owner}/{repo}"],
                       capture_output=True, text=True, timeout=180)
    if p.returncode == 0:
        rep.check("pass", "Build provenance", f"Verified: built by GitHub Actions in {owner}/{repo}")
    else:
        rep.check("info", "Build provenance",
                  "No attestation. Optional: adding actions/attest-build-provenance to the release workflow proves the jar was built from this repo")


def fetch_icon(url):
    """Downloads an image and re-encodes it as a fresh PNG, so nothing but pixels is ever published."""
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = 4096 * 4096
    data = http(url, accept="image/png,image/jpeg,image/*;q=0.8", limit=MAX_ICON)
    try:
        img = Image.open(io.BytesIO(data))
        fmt = img.format
        img.load()
    except Exception:
        raise ValueError("isn't a PNG or JPG image (SVG isn't accepted)") from None
    if fmt not in ("PNG", "JPEG", "GIF", "WEBP"):
        raise ValueError(f"is a {fmt} image; use PNG or JPG")
    img = img.convert("RGBA")
    img.thumbnail((256, 256))
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


def clone_tag(owner, repo, tag, dest):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_LFS_SKIP_SMUDGE="1")
    p = subprocess.run(["git", "-c", "core.symlinks=false", "clone", "--quiet", "--depth", "1", "--no-tags",
                        "--branch", tag, f"https://github.com/{owner}/{repo}.git", dest],
                       capture_output=True, text=True, timeout=600, env=env)
    return p.returncode == 0, p.stderr.strip()[:200]


def load_site():
    with open(SITE_FILE, encoding="utf-8") as fh:
        return json.load(fh)


def save_site(site):
    with open(SITE_FILE, "w", encoding="utf-8") as fh:
        json.dump(site, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


def find_listed(site, owner, repo):
    url = f"https://github.com/{owner}/{repo}".lower()
    for item in site.get("items", []):
        if (item.get("github") or "").rstrip("/").lower() == url:
            return item
    return None


def pick_jar(assets):
    jars = [a for a in assets if a["name"].lower().endswith(".jar")
            and not re.search(r"-(sources|javadoc|tests?)\.jar$", a["name"].lower())]
    return max(jars, key=lambda a: a["size"]) if jars else None


def sha256(data):
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------- scan

def run_checks(issue, workdir):
    """Runs every check for an issue. Returns (report, review data)."""
    rep = Report()
    raw = parse_form(issue.get("body"))
    fields, errors = validate_fields(raw)
    is_update = any(l["name"] == "plugin-update" for l in issue.get("labels", []))
    review = {"issue": issue["number"], "update": is_update, "name": fields.get("name"),
              "description": fields.get("description"), "tags": fields.get("tags"), "icon_url": fields.get("icon")}

    if errors:
        rep.check("fail", "Form fields", " ".join(errors))
    else:
        rep.check("pass", "Form fields", "Complete")
    if "owner" not in fields:
        review["status"] = "failed"
        return rep, review

    # Repository
    info = api_or_none(f"/repos/{fields['owner']}/{fields['repo']}")
    if not info or info.get("private"):
        rep.check("fail", "Public repository", "Not found, or not public")
        review["status"] = "failed"
        return rep, review
    owner, repo = info["owner"]["login"], info["name"]  # canonical names, after any renames
    review.update(owner=owner, repo=repo, repo_url=info["html_url"])
    rep.check("pass", "Public repository", info["full_name"])
    if info.get("archived"):
        rep.check("warn", "Repository is maintained", "The repository is archived")
    if not info.get("license"):
        rep.check("warn", "License", "No license file; others may not be allowed to use it")
    user = api_or_none(f"/users/{owner}")
    if user and user.get("created_at"):
        age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(user["created_at"].replace("Z", "+00:00"))).days
        rep.check("warn" if age < 30 else "info", "Owner account age",
                  f"{owner} was created {age} days ago" + (" (new accounts deserve extra care)" if age < 30 else ""))

    site = load_site()
    listed = find_listed(site, owner, repo)
    if listed and not is_update:
        rep.check("info", "Already listed", f"Approving updates the existing entry ({listed.get('version', '')})")

    # Release
    release = api_or_none(f"/repos/{owner}/{repo}/releases/latest")
    if not release:
        rep.check("fail", "GitHub release with a jar", "No published (non-draft, non-prerelease) release")
        review["status"] = "failed"
        return rep, review
    tag = release["tag_name"]
    asset = pick_jar(release.get("assets", []))
    review["tag"] = tag
    if listed and listed.get("sha256") and listed.get("version") != tag:
        review["compare_url"] = f"https://github.com/{owner}/{repo}/compare/{listed['version']}...{tag}"
    if not asset:
        rep.check("fail", "GitHub release with a jar", f"Release {tag} has no .jar attached")
        review["status"] = "failed"
        return rep, review
    if asset["size"] > MAX_JAR:
        rep.check("fail", "GitHub release with a jar", f"{asset['name']} is larger than {MAX_JAR // 1048576} MB")
        review["status"] = "failed"
        return rep, review
    uploader = (asset.get("uploader") or {}).get("login", "")
    rep.check("pass", "GitHub release with a jar", f"{tag}: {asset['name']}" + (f", uploaded by {uploader}" if uploader else ""))

    jar_bytes = http(asset["browser_download_url"], accept="application/octet-stream", limit=MAX_JAR)
    jar_path = os.path.join(workdir, "plugin.jar")
    with open(jar_path, "wb") as fh:
        fh.write(jar_bytes)
    review.update(asset_name=asset["name"], asset_url=asset["browser_download_url"], sha256=sha256(jar_bytes))

    # Source at the release tag
    src = os.path.join(workdir, "src")
    ok, err = clone_tag(owner, repo, tag, src)
    packages = set()
    if ok:
        rep.check("pass", "Source at the release tag", f"Cloned {tag}")
        packages = scan_source(src, rep)
    else:
        rep.check("fail", "Source at the release tag", f"Couldn't clone tag {tag}: {err}")

    scan_jar(jar_path, rep, packages)
    clamav([jar_path] + ([src] if ok else []), rep)
    provenance(jar_path, owner, repo, rep)

    # Icon
    if fields.get("icon"):
        try:
            fetch_icon(fields["icon"])
            rep.check("pass", "Icon", "Valid image (it's re-encoded as a new PNG when published)")
        except (ValueError, TooLarge, HTTPError, urllib.error.URLError, OSError) as e:
            msg = "is larger than 1 MB" if isinstance(e, TooLarge) else str(e)
            rep.check("fail", "Icon", f"The icon URL {msg}")

    review["status"] = "failed" if rep.failed else "passed"
    return rep, review


def cmd_scan(issue_no):
    ensure_labels()
    issue = api(f"/repos/{REPO}/issues/{issue_no}")
    labels = {l["name"] for l in issue["labels"]}
    if issue["state"] != "open" or labels & {"approved", "rejected"}:
        print("Issue is closed or already decided; not re-checking.")
        return
    if not labels & {"plugin-submission", "plugin-update"}:
        print("Not a plugin submission.")
        return

    with tempfile.TemporaryDirectory() as workdir:
        try:
            rep, review = run_checks(issue, workdir)
        except Exception as e:  # report unexpected errors on the issue instead of failing silently
            rep, review = Report(), {"issue": issue_no, "status": "failed"}
            rep.check("fail", "Checks ran", f"Unexpected error: {e}")
            print(f"::error::{e}")

    upsert_report(issue_no, render(rep, review))
    if review["status"] == "passed":
        set_labels(issue_no, add=["pending-review"], remove=["checks-failed"])
    else:
        set_labels(issue_no, add=["checks-failed"], remove=["pending-review"])

    title = issue["title"].strip()
    if review.get("name") and title.endswith(":"):
        api(f"/repos/{REPO}/issues/{issue_no}", "PATCH", {"title": f"{title} {review['name']}"})
    print(f"Checks {review['status']}.")


# --------------------------------------------------------------------------- approve / finish / reject

def refuse(issue_no, why):
    comment(issue_no, f"⚠️ Not published: {why}")
    set_labels(issue_no, remove=["approved"])
    print(f"::error::{why}")
    sys.exit(1)


def cmd_approve(issue_no, sender):
    perm = api(f"/repos/{REPO}/collaborators/{urllib.parse.quote(sender)}/permission")["permission"]
    if perm not in ("admin", "maintain", "write"):
        refuse(issue_no, f"only maintainers can approve, and {sender} has {perm} access.")
    issue = api(f"/repos/{REPO}/issues/{issue_no}")
    review = latest_review(issue_no)
    if not review or review.get("status") != "passed":
        refuse(issue_no, "the automated checks haven't passed for this issue.")

    # Re-download the exact file that was checked, and make sure it hasn't been swapped since.
    data = http(review["asset_url"], accept="application/octet-stream", limit=MAX_JAR)
    if sha256(data) != review["sha256"]:
        refuse(issue_no, "the release file has changed since it was checked. Edit the issue to run the checks again.")

    site = load_site()
    entry = find_listed(site, review["owner"], review["repo"])
    is_new = entry is None
    if is_new:
        entry = {}
        site.setdefault("items", []).append(entry)

    entry.update({
        "name": review["name"] or entry.get("name"),
        "github": review["repo_url"],
        "version": review["tag"],
        "download": review["asset_url"],
        "sha256": review["sha256"],
        "tags": review.get("tags") or entry.get("tags") or ["plugin"],
        "description": review.get("description") or entry.get("description", ""),
        "reviewed": dt.date.today().isoformat(),
        "reviewedBy": sender,
    })
    if is_new:
        entry["submittedBy"] = issue["user"]["login"]

    if review.get("icon_url"):
        png = fetch_icon(review["icon_url"])
        slug = re.sub(r"[^a-z0-9]+", "-", f"{review['owner']}-{review['repo']}".lower()).strip("-")
        os.makedirs(ICON_DIR, exist_ok=True)
        path = f"{ICON_DIR}/{slug}.png"
        with open(path, "wb") as fh:
            fh.write(png)
        entry["icon"] = path

    save_site(site)
    verb = "Add" if is_new else "Update"
    msg = f"{verb} {entry['name']} {review['tag']} (#{issue_no})\n\nReviewed and approved by {sender}.\nSHA-256: {review['sha256']}\n"
    with open(os.path.join(os.environ.get("RUNNER_TEMP", tempfile.gettempdir()), "commit-msg.txt"), "w") as fh:
        fh.write(msg)
    print(msg)


def cmd_finish(issue_no):
    owner, name = REPO.split("/")
    site_url = f"https://{owner.lower()}.github.io/{name}/"
    review = latest_review(issue_no) or {}
    comment(issue_no, f"🎉 Published **{md(review.get('name', 'the plugin'))}** `{md(review.get('tag', ''))}` to the site. "
                      f"It appears at {site_url} within a few minutes.")
    set_labels(issue_no, remove=["pending-review"])
    api(f"/repos/{REPO}/issues/{issue_no}", "PATCH", {"state": "closed", "state_reason": "completed"})
    try:
        api(f"/repos/{REPO}/pages/builds", "POST")
    except HTTPError as e:
        print(f"Couldn't request a Pages build ({e}); it will build on its own.")


def cmd_reject(issue_no):
    comment(issue_no, "This submission wasn't approved for the site. A maintainer may add details below.")
    set_labels(issue_no, remove=["pending-review"])
    api(f"/repos/{REPO}/issues/{issue_no}", "PATCH", {"state": "closed", "state_reason": "not_planned"})


# --------------------------------------------------------------------------- updates

def cmd_check_updates():
    ensure_labels()
    site = load_site()
    open_titles = {i["title"] for i in api(f"/repos/{REPO}/issues?labels=plugin-update&state=open&per_page=100")}
    for item in site.get("items", []):
        if not item.get("sha256"):
            continue  # only reviewed, pinned entries; entries using "auto" are the site owner's own
        m = REPO_RE.match(item.get("github", ""))
        if not m:
            continue
        release = api_or_none(f"/repos/{m.group(1)}/{m.group(2)}/releases/latest")
        if not release or release["tag_name"] == item.get("version"):
            continue
        title = f"Plugin update: {item['name']} {release['tag_name']}"
        if title in open_titles:
            continue
        body = form_body({"repo": item["github"], "name": item["name"], "description": item.get("description", ""),
                          "tags": ", ".join(item.get("tags", [])), "icon": ""})
        body += (f"\n---\nOpened automatically: {item['name']} published release `{release['tag_name']}`. "
                 f"The site keeps offering the reviewed version `{item.get('version')}` until this is approved.\n")
        issue = api(f"/repos/{REPO}/issues", "POST", {"title": title, "body": body, "labels": ["plugin-update"]})
        print(f"Opened #{issue['number']}: {title}")
        cmd_scan(issue["number"])


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("scan", "finish", "reject"):
        sub.add_parser(name).add_argument("--issue", type=int, required=True)
    a = sub.add_parser("approve")
    a.add_argument("--issue", type=int, required=True)
    a.add_argument("--sender", required=True)
    sub.add_parser("check-updates")
    args = p.parse_args()
    if not REPO or not TOKEN:
        sys.exit("GITHUB_REPOSITORY and GITHUB_TOKEN must be set (this runs in GitHub Actions).")

    if args.cmd == "scan":
        cmd_scan(args.issue)
    elif args.cmd == "approve":
        cmd_approve(args.issue, args.sender)
    elif args.cmd == "finish":
        cmd_finish(args.issue)
    elif args.cmd == "reject":
        cmd_reject(args.issue)
    elif args.cmd == "check-updates":
        cmd_check_updates()


if __name__ == "__main__":
    main()
