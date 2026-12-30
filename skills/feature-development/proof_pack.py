#!/usr/bin/env python3
"""Build a single self-contained HTML proof page from a JSON manifest.

A proof pack shows a reviewer what a change did: every scenario with its result,
before/after screenshots, recordings, captured text output, the list of tests and
a table of test runs. Media files stay on
disk and are referenced by relative URL (keep the page beside them, or use the
default output location); text evidence is inlined, escaped and capped at 200 KB.

Usage (from the plugin: python3 "${CLAUDE_PLUGIN_ROOT}/skills/feature-development/proof_pack.py"):
  python3 skills/feature-development/proof_pack.py MANIFEST.json [--out PATH] [--strict]
  python3 skills/feature-development/proof_pack.py MANIFEST.json --record SCENARIO_ID --verdict V
                                                   [--saw TEXT] [--reason TEXT]

  --out PATH   output file (default: index.html beside the manifest). Must not be
               the manifest or any file the manifest references (exit 2).
  --strict     exit 1 if any MISSING / REJECTED box was rendered, a scenario is Failed
               live, Not checked or Changed since checked, a reason is missing, or a
               listed test failed. Unclear and Not run live with a reason are gaps:
               they are printed, and the exit code stays 0. So are a run with the
               result "fail" (normal for a run that shows the state before the fix)
               and "raw" test output, which nobody but the reader can judge.
  --record ID  after looking at a scenario's evidence, write the verdict and the sha256
               of each evidence file and of "expect" into the manifest. Builds no page.

Manifest (JSON object; at least one section, run, scenario or test report is required;
"sections" and "runs" may be left out when "scenarios" or "tests" are used):
  {"feature": str, "title": str, "summary": str,
   "sections": [{"title": str, "notes": str?, "before": ITEM?, "after": ITEM?}],
   "runs": [{"label": str, "command": str, "result": "pass"|"fail"|"info",
             "output_path": str?}],
   "scenarios": [{"id": str, "title": str, "expect": str, "source": str?,
                  "verdict": "pass"|"fail"|"unclear"|"not_run" (absent: not checked),
                  "saw": str?, "reason": str?, "covered_by": [test name]?,
                  "expect_sha256": str? (written by --record),
                  "evidence": [ITEM + "contains": [str]?, "absent": [str]?, "sha256": str?]}],
   "tests": [{"label": str, "report": JUnit XML file or folder, "base_report": same?,
              "exit_code": int?} | {"label": str, "raw": text file path, "exit_code": int?}]}
  ITEM = {"kind": "image"|"video"|"text"|"html", "path": str, "caption": str?}
  kind: image -> <img>, video -> <video controls>, text -> inlined <pre>,
        html -> link only (never inlined).

Scenarios: the script decides, not the agent. A "pass" becomes Failed live when evidence
is missing, rejected or empty, an image is not a picture, there is no evidence or no
"saw", a "contains" string is not in the file or an "absent" string is (whole file, text
evidence only). Evidence that breaks a "contains" or "absent" rule also turns "unclear"
and "not_run" into Failed live. A scenario becomes Changed since checked when a file no
longer has its recorded sha256 or "expect" was edited after --record, and a "pass" is Not
checked when no sha256 was recorded. "unclear" and "not_run" need a reason.
"not_run" with nothing in "covered_by" is a gap, and so is a covering test that failed,
was skipped, is not in the report, or can't be confirmed because no report was read.
Copy the names in "covered_by" from the report. A file or class may come first
(tests/test_a.py::A::test_x) and must then match; parameters and "()" may be left out.

Tests: every test in the report is listed by name. New means it is not in base_report
(the same report from the base commit); tests that are only there are listed as removed.
A folder stands for all *.xml files directly in it (Gradle writes one per class).
"raw" is shown as text and not read. Give the runner's "exit_code": if it is not 0 and the
report lists no failure, the report is not complete and --strict fails. Jest needs this:
jest-junit leaves out a suite that can't load, unless JEST_JUNIT_REPORT_TEST_SUITE_ERRORS=true
is set (with that variable the suite is listed as failed).

Masking: when scenarios or tests are used, obvious secrets (known key and token formats,
private keys, Authorization and Cookie headers, passwords in URLs, password/secret/token/
api key fields) are masked in all text on the page, and colour codes are removed. Without
them the page is as it always was.

Security: every string is html.escape'd and every URL percent-encoded. Every path
must be a regular file that resolves inside the manifest's directory (no absolute
paths, no .., no symlink escapes, no dirs/FIFOs/NUL/empty). A bad path renders a
REJECTED box, a nonexistent file a MISSING box. The page is written atomically
(temp file + os.replace) as UTF-8. A test report with a DOCTYPE, an unusual encoding,
over 20 MB (a folder: in total) or over 50,000 tests is refused.

Exit codes: 0 ok; 1 --strict and something is not proven (see above); 2 invalid or empty
manifest, an unsafe/unwritable --out, or a --record that can't be done (one-line stderr,
no output written). With scenarios or tests, one summary line goes to stderr.
"""
import argparse
import codecs
import contextlib
import hashlib
import html
import json
import os
import re
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import PurePosixPath, PureWindowsPath
from urllib.parse import quote

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

TEXT_LIMIT = 200 * 1024
KINDS = ("image", "video", "text", "html")
RESULTS = ("pass", "fail", "info")

VERDICTS = ("pass", "fail", "unclear", "not_run")
FAILED, CHANGED, UNCHECKED = "Failed live", "Changed since checked", "Not checked"
NOT_RUN, UNCLEAR, PASSED = "Not run live", "Unclear", "Passed live"
# Result -> badge colour, worst first. This is also the order used in every summary.
RESULT_BADGES = {FAILED: "fail", CHANGED: "warn", UNCHECKED: "warn", NOT_RUN: "warn", UNCLEAR: "warn", PASSED: "pass"}
NOT_PROVEN = (FAILED, CHANGED, UNCHECKED)
NO_REASON = "No reason given"

STATUS_BADGES = {"Failed": "fail", "Skipped": "info", "Passed": "pass"}
REPORT_LIMIT = 20 * 1024 * 1024  # one report, or all reports in a folder
FOLDER_FILES = 2000
TESTS_LIMIT = 50000
# Python has codecs that take minutes on a large file, so only the ones runners use.
REPORT_ENCODINGS = ("utf-8", "utf-16", "ascii", "iso8859-1", "cp1252")
FOLD_ABOVE = 20  # longer lists of tests start folded
MESSAGE_LIMIT = 4000  # characters of one failure message
FULL_MESSAGES = 50  # after this many failures only the first line or so is shown
MASK_MARGIN = 64 * 1024  # read past the display limit, so a secret cut by it is still recognised

_CSS = """
:root{--bg:#faf7f2;--fg:#1a1a1a;--muted:#6b6459;--card:#ffffff;--border:#ddd2c0;
--accent:#b45309;--pass:#166534;--pass-bg:#dcfce7;--fail:#991b1b;--fail-bg:#fee2e2;
--info:#1e40af;--info-bg:#dbeafe;--warn:#92400e;--warn-bg:#fef3c7;--code-bg:#f0e9dd}
@media (prefers-color-scheme: dark){:root{--bg:#161412;--fg:#ece6dc;--muted:#a39b8d;
--card:#201d1a;--border:#3a342d;--accent:#f59e0b;--pass:#86efac;--pass-bg:#14532d;
--fail:#fca5a5;--fail-bg:#7f1d1d;--info:#93c5fd;--info-bg:#1e3a8a;--warn:#fcd34d;
--warn-bg:#78350f;--code-bg:#2a2622}}
*{box-sizing:border-box}
body{margin:0;padding:24px 16px 48px;background:var(--bg);color:var(--fg);
font-family:system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;line-height:1.5}
main{max-width:1100px;margin:0 auto}
h1{font-size:1.8rem;margin:0 0 4px}
h2{font-size:1.25rem;margin:0 0 8px}
.feature{color:var(--accent);font-weight:600;font-size:.85rem;text-transform:uppercase;letter-spacing:.06em}
.summary,.notes{color:var(--muted);margin:8px 0 0;white-space:pre-wrap}
section{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:16px;margin:20px 0}
.cols{display:flex;gap:16px;flex-wrap:wrap;margin-top:12px}
.col{flex:1 1 320px;min-width:0}
.col h3{margin:0 0 6px;font-size:.8rem;text-transform:uppercase;letter-spacing:.06em;color:var(--muted)}
img,video{max-width:100%;height:auto;border:1px solid var(--border);border-radius:6px;display:block}
figcaption,.caption{color:var(--muted);font-size:.85rem;margin-top:4px}
figure{margin:0}
pre{background:var(--code-bg);border:1px solid var(--border);border-radius:6px;padding:10px 12px;
overflow:auto;max-height:480px;font-family:Menlo,Consolas,monospace;font-size:.85rem;margin:0}
code{background:var(--code-bg);padding:1px 5px;border-radius:4px;font-family:Menlo,Consolas,monospace;font-size:.9em}
.box{border-radius:6px;padding:8px 12px;font-weight:600;margin:0}
.box.missing,.box.rejected{background:var(--fail-bg);color:var(--fail);border:1px solid var(--fail)}
.box.note{background:var(--warn-bg);color:var(--warn);border:1px solid var(--warn);font-weight:400;margin-top:6px}
table{border-collapse:collapse;width:100%;background:var(--card);border:1px solid var(--border)}
th,td{text-align:left;vertical-align:top;padding:8px 10px;border-bottom:1px solid var(--border)}
th{font-size:.8rem;text-transform:uppercase;letter-spacing:.05em;color:var(--muted)}
.badge{display:inline-block;padding:1px 10px;border-radius:999px;font-size:.8rem;font-weight:700}
.badge.pass{background:var(--pass-bg);color:var(--pass)}
.badge.fail{background:var(--fail-bg);color:var(--fail)}
.badge.info{background:var(--info-bg);color:var(--info)}
details{margin-top:6px}
"""

# Added after _CSS only when scenarios or tests are used, so older pages keep their exact bytes.
_NEW_CSS = """
:root{color-scheme:light dark}
:root[data-theme="light"]{color-scheme:light;--bg:#faf7f2;--fg:#1a1a1a;--muted:#6b6459;--card:#ffffff;--border:#ddd2c0;
--accent:#b45309;--pass:#166534;--pass-bg:#dcfce7;--fail:#991b1b;--fail-bg:#fee2e2;
--info:#1e40af;--info-bg:#dbeafe;--warn:#92400e;--warn-bg:#fef3c7;--code-bg:#f0e9dd}
:root[data-theme="dark"]{color-scheme:dark;--bg:#161412;--fg:#ece6dc;--muted:#a39b8d;
--card:#201d1a;--border:#3a342d;--accent:#f59e0b;--pass:#86efac;--pass-bg:#14532d;
--fail:#fca5a5;--fail-bg:#7f1d1d;--info:#93c5fd;--info-bg:#1e3a8a;--warn:#fcd34d;
--warn-bg:#78350f;--code-bg:#2a2622}
body{overflow-wrap:anywhere}
a{color:var(--info)}
pre{white-space:pre-wrap}
.badge{white-space:nowrap}
.badge.warn{background:var(--warn-bg);color:var(--warn)}
.totals{display:flex;flex-wrap:wrap;gap:8px;list-style:none;margin:8px 0 0;padding:0}
.totals li{border:1px solid var(--border);border-radius:8px;padding:6px 12px;font-size:.9rem}
.totals b{font-size:1.25rem;margin-right:4px}
.totals .fail b{color:var(--fail)}.totals .warn b{color:var(--warn)}.totals .pass b{color:var(--pass)}
.overview h3,.report h3{font-size:1rem;margin:16px 0 0}
.attention{margin:8px 0 0;padding:0;list-style:none}
.attention li{padding:8px 0;border-top:1px solid var(--border)}
.attention p{margin:2px 0 0;color:var(--muted)}
.scenario{border-top:1px solid var(--border);padding:16px 0}
.scenario:last-child{padding-bottom:0}
.scenario header{display:flex;flex-wrap:wrap;gap:4px 10px;align-items:center}
.scenario header h3{font-size:1.05rem;margin:0}
.scenario .col h3{text-transform:none;letter-spacing:0;font-family:Menlo,Consolas,monospace}
.scenario dl{display:grid;grid-template-columns:max-content 1fr;gap:4px 14px;margin:8px 0 0}
.scenario dt{color:var(--muted)}
.scenario dd{margin:0;white-space:pre-wrap}
.scenario pre{max-height:320px}
.reasons{margin:10px 0 0;padding:8px 12px 8px 28px;border-radius:6px;background:var(--warn-bg);color:var(--warn)}
.reasons.fail{background:var(--fail-bg);color:var(--fail)}
.report+.report{margin-top:24px}
.report summary{cursor:pointer;font-weight:600}
.tests{list-style:none;margin:4px 0 0;padding:0}
.test{padding:6px 0;border-top:1px solid var(--border)}
.test .name{font-family:Menlo,Consolas,monospace;font-size:.88rem;margin-right:8px}
.test .badge{margin-right:8px}
.test .name,.test .where{display:inline-block}
.test .where{color:var(--muted);font-size:.85rem;margin-right:8px}
.test p{margin:4px 0 0;color:var(--muted)}
.tag{font-size:.75rem;color:var(--muted)}
.tag.new{color:var(--info);font-weight:700}
@media (max-width:640px){body{padding:16px 10px 32px}section{padding:12px}
.scenario dl{grid-template-columns:1fr;gap:0}.scenario dd{margin-bottom:6px}
table,tbody,tr,td{display:block}thead{display:none}td{border:0;padding:4px 10px}
tr{border-bottom:1px solid var(--border);padding:6px 0}}
"""

# -- masking -----------------------------------------------------------
# Quantifiers are bounded, or anchored on a literal, so hostile text can't make them slow.
MASK = "[masked]"
_SECRET_NAME = (
    r"(?:password|passwd|passphrase|passcode|pwd|secret|token|credential"
    r"|(?:api|access|account|secret|private|signing|encryption|auth|client)[ _-]?key"
    r"|(?<![A-Za-z])pass|(?-i:(?<=[a-z])Pass))"
    r"(?:[_-]?(?:confirmation|base|value)|\d)?"
)
# An unquoted value runs to the next space, minus closing punctuation and the start of the next field.
_UNQUOTED = (
    r"""(?:(?![&,;](?:\s|\Z|[\w.\[\]-]{1,40}(?:[ ][\w.-]{1,40})?[ ]?[:=])"""
    r"""|[)\]}]{1,4}(?:[\s,;]|\Z)|["'](?:[\s,;)\]}>\\]|\Z)|</)\S)+"""
)
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----.*?"
    r"(?:-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----|\Z)",
    re.S,
)
_FIELD = re.compile(
    r"""(?P<name>%s)\]?(?:\\{0,8}["'])?[ \t]*(?P<sep>=>|[=!]==?|[:=])[ \t]*"""
    r"""(?:(?P<open>\\{1,8}["'])(?P<escaped>.*?)(?=\\{1,8}["']|\n|\Z)"""
    r"""|"(?P<double>(?:[^"\\\n]|\\.)*)|'(?P<single>(?:[^'\\\n]|\\.)*)|(?P<bare>%s))"""
    % (_SECRET_NAME, _UNQUOTED),
    re.I,
)
_FIELD_START = re.compile(r"""[\n"'{,(\[?&;][ \t<>*+|-]*[\w.-]*\Z""")
_XML_FIELD = re.compile(
    r"(?P<head><(?:[\w.-]{1,40}:)?[\w.-]{0,40}?(?P<name>%s)(?:\s[^<>]{0,200})?>)"
    r"(?P<value><!\[CDATA\[[^\]]{0,4000}\]\]>|[^<]+)(?=</)" % _SECRET_NAME,
    re.I,
)
# Values that say something about a secret, and references to one.
_NOT_A_SECRET = re.compile(
    r"(?:null|none|nil|undefined|true|false|yes|no|ok|error|string|text|passed|failed|skipped|required|optional"
    r"|missing|invalid|valid|expired|incorrect|wrong|empty|blank|refused|rejected|accepted|denied|unauthorized"
    r"|forbidden|mismatch|changed|unchanged|updated|reset|set|unset|present|absent|hidden|disabled|enabled)[.!]*\Z"
    r"|\$\{?(?-i:[A-Z_][A-Z0-9_]*)\}?\Z|\$?\{\{",
    re.I,
)
_PAGE_TOKEN = re.compile(r"(?:page|next|continuation|pagination)[_-]?\Z", re.I)
_COOKIE = re.compile(
    r"""(?P<head>(?P<set>set-)?cookie(?:(?:\\{0,8}["'])?[ \t]*:|["'],)[ \t]*)(?P<rest>\[[^\]]{0,4000}\]|[^\r\n]*)""", re.I)
_COOKIE_NAME = r"""[^=;,\s"'\\]+="""
_COOKIE_LIST = re.compile(  # name=value; name=value
    r"""\\{0,8}["']?{0}(?:;[ \t]*{0})*""".replace("{0}", r"""[^=;\s"'\\]*(?:=(?:"[^"\r\n\\]*"|[^;\s"'\\]*))?"""))
_COOKIE_VALUE = re.compile(r"""(%s)(?:"[^"\r\n\\]+"|[^;\s"'\\]+)""" % _COOKIE_NAME)
_SET_COOKIE_VALUE = re.compile(  # only the cookie itself, not Path=/ and the like
    r"""((?:\A\\{0,8}["']?|,[ ]*|\[\s*\\{0,8}["']|,\s*\\{0,8}["'])%s)(?:"[^"\r\n\\]+"|(?:[^;,\s"'\\]|,(?=[^\s"']))+)""" % _COOKIE_NAME)
_ENV_KEY = re.compile(r"""(?<![A-Za-z0-9])([A-Z][A-Z0-9_]{0,60}?_KEY["']?[ \t]*[:=][ \t]*["']?)([A-Za-z0-9+/=_.-]{16,})""")
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]{0,2000}(?:\x07|\x1b\\))?")
_ANSI_BYTES = re.compile(_ANSI.pattern.encode("ascii"))
_REPLACEMENTS = [
    # --password VALUE, and curl -u user:VALUE
    (re.compile(r"""((?<![\w-])--[\w-]{0,40}?%s[ \t]+)(?!-)(?:"[^"\n]*"|'[^'\n]*'|\S+)""" % _SECRET_NAME, re.I), r"\1" + MASK),
    (re.compile(r"""(\bcurl\b(?:[^\n]|(?<=\\)\n){0,300}?[ \t](?:-u|--user)[ \t=]*["']?[^\s:"']{1,200}:)[^\s"']+"""),
     r"\1" + MASK),
    # Authorization headers: keep the scheme, or mask the whole value
    (re.compile(
        r"""(authorization(?:(?:\\{0,8}["'])?[ \t]*[:=][ \t]*(?:\\{0,8}["'])?|["'],[ \t]*["'])"""
        r"""(?:bearer|basic|token|apikey|negotiate)[ \t]+)[^\s"',;\\]+""", re.I), r"\1" + MASK),
    (re.compile(
        r"""(authorization(?:["']?[ \t]*[:=][ \t]*|["'],[ \t]*))(?!["']?(?:bearer|basic|token|apikey|negotiate)[ \t])"""
        r"""(?!null|none|true|false|\{|\[)(?:(["'])(?:(?!\2)[^\\\r\n]|\\.)+|[^\s"'][^\r\n]*)""", re.I),
     r"\1\2" + MASK),
    (re.compile(r"\b([Bb]earer[ \t]+)(?=[\w.~+/=-]*\d)[\w.~+/=-]{16,}"), r"\1" + MASK),
    # user:VALUE@host in a URL, but not host:port/...@
    (re.compile(r"""(://[^\s:/@"']*:)(?!\d{1,5}[/?\#])[^\s/"']+(?=@)"""), r"\1" + MASK),
    # well-known key and token formats
    (re.compile(
        r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])"
        r"|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|glpat-[\w-]{16,}"
        r"|xox[a-z]-[\w-]{10,}|xapp-[\w-]{10,}|hooks\.slack\.com/services/[\w/-]+"
        r"|(?<![A-Za-z0-9])[sr]k_(?:live|test)_\w{10,}|whsec_\w{16,}"
        r"|(?<![\w-])sk-(?=[\w-]*\d)[\w-]{20,}"
        r"|AIza[\w-]{30,}|ya29\.[\w-]{20,}|GOCSPX-[\w-]{20,}"
        r"|npm_[A-Za-z0-9]{30,}|pypi-[\w-]{50,}|hf_[A-Za-z0-9]{30,}|shp(?:at|ca|pa|ss)_[0-9a-fA-F]{32}"
        r"|dop_v1_[0-9a-f]{40,}|(?<![\w.-])SG\.[\w-]{16,}\.[\w-]{16,}"
        r"|(?<![\w-])eyJ[\w-]{10,}(?:\.[\w-]+){1,4}"), MASK),
]


def _is_ordinary(name, value, before):
    """True for a value that is not a secret although its field has a secret's name."""
    name = name.lower()
    if _NOT_A_SECRET.match(value):
        return True
    if len(value.split()) >= 3 and not name.startswith("passphrase"):  # a message, such as a validation error
        return True
    is_pass = re.match(r"pass(?![a-z])", name)  # also the word for a test that passed
    if re.match(r"[\d.]+\Z", value) and (is_pass or (len(value) < 6 and not name.startswith(("pass", "pwd")))):
        return True
    return name.startswith("token") and bool(_PAGE_TOKEN.search(before))


def _mask_field(match):
    text, start = match.string, match.start()
    before = ("\n" if start < 60 else "") + text[max(0, start - 60):start]
    value = next(v for v in match.group("escaped", "double", "single", "bare") if v is not None)
    if not value or value.startswith(MASK[:-1]) or _is_ordinary(match.group("name"), value, before):
        return match.group(0)
    if match.group("bare") is not None:
        name, sep = match.group("name").lower(), match.group("sep")
        if sep == ":" and value[0] in "{[":  # the field holds an object or a list
            return match.group(0)
        if name.startswith("pwd") and value.startswith("/"):  # the shell's PWD
            return match.group(0)
        if sep != "=":
            # "wrong password: 401" is prose. Mask a header, a YAML field, or what looks like a key.
            is_field = sep == ":" and _FIELD_START.search(before)
            if re.match(r"pass(?![a-z])", name) and not re.search(r"\w\Z", before):  # "PASS: test_login"
                return match.group(0)
            if not is_field and not (len(value) >= 8 and re.search(r"\d", value) and re.search(r"[A-Za-z]", value)):
                return match.group(0)
    whole = match.group(0)
    return whole[: len(whole) - len(value)] + MASK


def _mask_xml_field(match):
    value = match.group("value").strip()
    if not value or _is_ordinary(match.group("name"), value, match.string[max(0, match.start("name") - 60):match.start("name")]):
        return match.group(0)
    return match.group("head") + MASK


def _mask_cookies(match):
    rest = match.group("rest")
    if match.group("set") or rest.startswith("["):
        return match.group("head") + _SET_COOKIE_VALUE.sub(r"\1" + MASK, rest)
    end = _COOKIE_LIST.match(rest).end()
    return match.group("head") + _COOKIE_VALUE.sub(r"\1" + MASK, rest[:end]) + rest[end:]


def _mask_env_key(match):
    value = match.group(2)
    kinds = [re.search(k, value) for k in ("[a-z]", "[A-Z]", "[0-9]")]
    long_runs = [r for r in re.findall(r"[A-Za-z0-9+/]{16,}", value) if re.search(r"\d", r) and re.search(r"[A-Za-z]", r)]
    return match.group(1) + MASK if all(kinds) or long_runs else match.group(0)


def mask(text):
    """Remove colour codes and replace obvious secrets. Names, emails, ids, hashes and phone numbers stay."""
    text = _ANSI.sub("", text)
    text = _PRIVATE_KEY.sub(MASK, text)
    text = _FIELD.sub(_mask_field, text)
    text = _XML_FIELD.sub(_mask_xml_field, text)
    text = _COOKIE.sub(_mask_cookies, text)
    text = _ENV_KEY.sub(_mask_env_key, text)
    for pattern, replacement in _REPLACEMENTS:
        text = pattern.sub(replacement, text)
    return text


def one_line(text):
    return " ".join(mask(text).split())


# -- scenarios ---------------------------------------------------------
_PICTURE = re.compile(  # PNG, JPEG, GIF, WebP, BMP, AVIF, or SVG after its XML header
    rb"\x89PNG\r\n\x1a\n|\xff\xd8\xff|GIF8|RIFF.{4}WEBP|BM|.{4}ftypavi[fs]"
    rb"|(?:\xef\xbb\xbf)?\s*(?:(?:<\?[^>]*>|<!--(?:(?!-->).)*-->|<!DOCTYPE svg[^>\[]*(?:\[[^\]]*\]\s*)?>)\s*)*<(?:svg:)?svg[\s>/]",
    re.S,
)


def fingerprint(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def scan(full, needles):
    """Read the whole file once, whatever its size. Return (sha256, the needles found in it, its start).
    Text is searched as it is and without colour codes, which can sit in the middle of a word."""
    wanted = {n: n.encode("utf-8") for n in needles}
    keep = max([len(b) for b in wanted.values()] or [1]) - 1
    digest, found, start, tails = hashlib.sha256(), set(), b"", [b"", b""]
    with open(full, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            start = start or block[:4096]
            digest.update(block)
            for i, part in enumerate((block, _ANSI_BYTES.sub(b"", block))):
                window = tails[i] + part
                found.update(n for n, b in wanted.items() if b in window)
                tails[i] = window[max(0, len(window) - keep):] if keep else b""
    return digest.hexdigest(), found, start


def blank(scenario, key):
    return not scenario.get(key, "").strip()


def examine(base, s):
    """Decide a scenario's result. Return (result, [why], the evidence files used)."""
    files = Renderer(base, base)  # only to find files; the page's own renderer counts problems
    wrong, broken_rules, changed, unmarked = [], [], [], []
    for ev in s.get("evidence", []):
        path, contains, absent = ev["path"], ev.get("contains", []), ev.get("absent", [])
        full, err = files.resolve(path)
        if err or ev["kind"] not in KINDS:
            wrong.append("%s is missing or was rejected" % path)
            continue
        try:
            digest, found, start = scan(full, contains + absent)
        except OSError:
            wrong.append("%s could not be read" % path)
            continue
        if not start:
            wrong.append("%s is empty" % path)
        elif ev["kind"] == "image" and not _PICTURE.match(start):
            wrong.append("%s is not a picture" % path)
        broken_rules.extend("%s does not contain \u201c%s\u201d" % (path, n) for n in contains if n not in found)
        broken_rules.extend("%s contains \u201c%s\u201d" % (path, n) for n in absent if n in found)
        stored = ev.get("sha256", "").lower()
        if not re.match(r"[0-9a-f]{64}\Z", stored):
            unmarked.append(path)
        elif stored != digest:
            changed.append(path)
    wrong += broken_rules
    changed_why = ["%s changed after it was checked" % p for p in changed]
    if s.get("expect_sha256") and s["expect_sha256"] != fingerprint(s["expect"]):
        changed_why.append("What was expected changed after it was checked")

    verdict = s.get("verdict")
    if verdict == "pass":
        if not s.get("evidence"):
            wrong.append("there is no evidence")
        if blank(s, "saw"):
            wrong.append("nobody wrote down what was seen")
        if wrong:
            return FAILED, ["Marked as passed, but " + "; ".join(wrong)] + changed_why, files.used
        if not changed_why and unmarked:
            return UNCHECKED, ["%s has no fingerprint: look at it, then use --record" % p for p in unmarked], files.used
    if verdict is None:
        return UNCHECKED, ["Nobody has looked at this yet"] + wrong, files.used
    if verdict == "fail":
        return FAILED, wrong + changed_why, files.used
    if verdict != "pass" and broken_rules:
        return FAILED, ["Marked as %s, but %s" % (verdict.replace("_", " "), "; ".join(wrong))] + changed_why, files.used
    why = wrong + changed_why
    if verdict in ("unclear", "not_run") and blank(s, "reason"):
        why.append(NO_REASON)
    if verdict == "not_run" and not s.get("covered_by"):
        why.append("Gap: no test covers it")
    if changed_why:
        return CHANGED, why, files.used
    return {"pass": PASSED, "unclear": UNCLEAR, "not_run": NOT_RUN}[verdict], why, files.used


# -- test reports ------------------------------------------------------
class ReportError(Exception):
    pass


def local(node):
    """Tag name without its namespace."""
    return node.tag.rsplit("}", 1)[-1]


def clean_xml(text):
    """Remove colour codes and the characters XML forbids. Node's reporter writes both as they are."""
    text = _ANSI.sub("", re.sub(r"&#(?:x0*1b|0*27);", "\x1b", text, flags=re.I))
    text = re.sub(r"&#(?:x0*(?:[0-8bcef]|1[0-9a-f])|0*(?:[0-8]|1[124-9]|2[0-9]|3[01]));", "", text, flags=re.I)
    return re.sub("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "", text)


def read_xml(full):
    """Parse a report, refusing anything that could define entities."""
    try:
        with open(full, "rb") as fh:
            data = fh.read(REPORT_LIMIT + 1)
    except OSError:
        raise ReportError("it can't be read")
    if len(data) > REPORT_LIMIT:
        raise ReportError("it is over %d MB" % (REPORT_LIMIT // (1024 * 1024)))
    # Decode here, so that the check below and the parser see the same characters.
    declared = re.match(rb"""(?:\xef\xbb\xbf)?<\?xml[^>]{0,200}?encoding=["']([\w.-]+)""", data)
    if data[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
        encoding = "utf-16"
    else:
        encoding = declared.group(1).decode("ascii") if declared else "utf-8"
    try:
        if codecs.lookup(encoding).name not in REPORT_ENCODINGS:
            raise ReportError("its encoding is not UTF-8, UTF-16, ASCII, ISO-8859-1 or Windows-1252")
        text = data.decode(encoding)
    except (LookupError, ValueError):
        raise ReportError("its encoding is unknown or wrong")
    # Clean before looking for a DOCTYPE: a removed character could be hiding one.
    text = clean_xml(text[1:] if text.startswith("\ufeff") else text)
    # A DOCTYPE is only possible before the first element. Later on, "<!DOCTYPE" is text in a CDATA block.
    pos, prolog = 0, re.compile(r"\s+|<\?.*?\?>|<!--.*?-->", re.S)
    part = prolog.match(text)
    while part:
        pos = part.end()
        part = prolog.match(text, pos)
    if re.match(r"<!DOCTYPE", text[pos:pos + 9], re.I):
        raise ReportError("it has a DOCTYPE, which can hide an entity attack")
    if not re.match(r"<[\w:]", text[pos:pos + 2]):
        raise ReportError("it is not XML")
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, ValueError):
        raise ReportError("it is not valid XML")
    if local(root) not in ("testsuites", "testsuite"):
        raise ReportError("it is not a JUnit report")
    return root


def read_test(node, suites, is_suite=False):
    """One <testcase>, or a <testsuite> that failed before its tests could run."""
    bad = [c for c in node if local(c) in ("failure", "error")]
    skips = [c for c in node if local(c) == "skipped"]
    state, result = node.get("status", "").lower(), node.get("result", "").lower()
    if any(c.get("type") == "todo" for c in skips):  # Node: a todo may fail without failing the run
        status = "Skipped"
    elif bad or state in ("failed", "failure", "error", "broken"):
        status = "Failed"
    elif skips or state in ("notrun", "skipped", "disabled") or result in ("skipped", "suppressed"):
        status = "Skipped"
    else:
        status = "Passed"
    messages = []
    for c in (skips if status == "Skipped" else bad):
        message, text = c.get("message", "").strip(), "".join(c.itertext()).strip()
        if status == "Skipped":
            messages.append(message or text)
        else:
            messages.append(text if message in text else (message + "\n\n" + text).strip())
    # Node writes classname="test" on every test; the enclosing suites say more.
    where = "" if is_suite else node.get("classname", "")
    if where in ("", "test"):
        where = " \u203a ".join(suites)
    return {
        "name": node.get("name") or "(no name)",
        "where": where,
        "status": status,
        "kind": "Error" if bad and all(local(c) == "error" for c in bad) else "Failure",
        "message": "\n\n".join(m for m in messages if m),
        "reported_bad": bool(bad),
        "new": None,
    }


def read_tests(root, limit):
    """Every test in the report, in its order. Suites can be nested."""
    tests, stack = [], [(root, ())]
    while stack:
        node, suites = stack.pop()
        if local(node) == "testcase":
            tests.append(read_test(node, suites))
        elif any(local(c) in ("failure", "error") for c in node):
            tests.append(read_test(node, suites, is_suite=True))
        if len(tests) > limit:
            raise ReportError("it lists over {:,} tests".format(TESTS_LIMIT))
        if local(node) == "testsuite" and node.get("name"):
            suites = (suites + (node.get("name"),))[-8:]
        stack.extend((c, suites) for c in reversed(node) if local(c) in ("testsuite", "testcase"))
    return tests


def counted_failures(root):
    """Failures and errors that the report's own totals claim."""
    def total(node):
        values = [node.get(k, "") for k in ("failures", "errors")]
        return sum(int(v) for v in values if re.match(r"[0-9]{1,9}\Z", v))
    return total(root) or sum(total(c) for c in root if local(c) == "testsuite")


def mark_new(tests, base_tests):
    """New: not in the base report. For repeated names, only the extra ones are new.
    Return the (where, name) of every base test that is gone."""
    known = Counter((t["where"], t["name"]) for t in base_tests)
    for t in tests:
        key = (t["where"], t["name"])
        t["new"] = known[key] == 0
        known[key] -= 1 if known[key] else 0
    return list(known.elements())


_PARAMETERS = re.compile(r"(?<=\S)\[.*\]\Z", re.S)
_SOURCE_FILE = re.compile(r"\.(?:py|[cm]?[jt]sx?|rb|go|java|kt|php|cs|dart|swift|exs?|rs)(?!\w)")


def shorter_names(name):
    """The name, then without a trailing "()", then without its parameters."""
    bare = _PARAMETERS.sub("", name)
    names = [name, name, bare, bare]
    names[1::2] = [n[:-2] if n.endswith("()") and len(n) > 2 else n for n in names[1::2]]
    return list(dict.fromkeys(names))


def same_place(place, where):
    """Does "tests/test_a.py::A" name the same place as the report's "tests.test_a.A"?"""
    given, known = ([w for w in re.split(r"\W+", _SOURCE_FILE.sub("", x)) if w] for x in (place, where))
    inside = any(known[i:i + len(given)] == given for i in range(len(known) - len(given) + 1))
    return not known or inside or given[-len(known):] == known


class TestIndex:
    """Finds the tests that a name in "covered_by" means."""

    def __init__(self, tests):
        self.exact, self.short, self.endings = {}, {}, {}
        for t in tests:
            self.exact.setdefault(t["name"], []).append(t)
            for name in shorter_names(t["name"]):
                self.short.setdefault(name, []).append(t)
            words = t["name"].split(" ")[-12:]  # "Cart > adds item" is also "adds item"
            for i in range(1, len(words)):
                self.endings.setdefault(" ".join(words[i:]), []).append(t)

    def find(self, name):
        for wanted in shorter_names(name):
            parameters = _PARAMETERS.search(wanted)
            cut = parameters.start() if parameters else len(wanted)
            for index, separators in ((self.exact, ("", "::", "#", ".")), (self.short, ("", "::", "#", ".")),
                                      (self.endings, ("", "::"))):
                for sep in separators:
                    place, _, last = wanted[:cut].rpartition(sep) if sep else ("", "", wanted[:cut])
                    found = [t for t in index.get(last + wanted[cut:], []) if not place or same_place(place, t["where"])]
                    if found and (place or not sep):
                        return found
        return []


def coverage_gaps(names, index):
    """Why these tests don't cover a scenario. index is None when no report could be read."""
    if index is None:
        return ["Gap: no machine-read test report confirms %s" % name for name in names]
    gaps = []
    for name in names:
        found = {t["status"] for t in index.find(name)}
        if not found:
            gaps.append("Gap: %s is not in the test report" % name)
        elif "Failed" in found:
            gaps.append("Gap: %s failed" % name)
        elif "Passed" not in found:
            gaps.append("Gap: %s was skipped" % name)
    return gaps


def count_tests(tests):
    """'9 tests: 2 failed, 2 skipped, 5 passed; 6 new, 3 existing'"""
    by_status = Counter(t["status"] for t in tests)
    text = "%d test%s: " % (len(tests), "" if len(tests) == 1 else "s")
    text += ", ".join("%d %s" % (by_status[s], s.lower()) for s in STATUS_BADGES if by_status[s])
    known = [t for t in tests if t["new"] is not None]
    if known:
        new = sum(t["new"] for t in known)
        text += "; %d new, %d existing" % (new, len(known) - new)
        if len(known) < len(tests):
            text += ", %d not known" % (len(tests) - len(known))
    return text


class ManifestError(Exception):
    pass


class Renderer:
    def __init__(self, base_dir, out_dir, new=False):
        self.base = os.path.realpath(base_dir)
        self.out_dir = os.path.realpath(out_dir)
        self.problems = 0
        self.used = set()
        self.new = new  # scenarios or tests are used: mask secrets, add the new parts
        self.scenarios = []  # (scenario, result, [why])
        self.reports = []  # {"label", "tests", "problems", "raw"}
        self.failed_runs = []  # labels
        self.index = None  # TestIndex, once a report was read

    def esc(self, text):
        return html.escape(mask(text) if self.new else text)

    # -- path handling -------------------------------------------------
    def resolve(self, rel, folder_ok=False):
        """Return (full_path, error_box_html). Exactly one is not None."""
        if not isinstance(rel, str) or not rel or "\x00" in rel:
            return None, self._reject(rel, "invalid path")
        if (
            os.path.isabs(rel)
            or PureWindowsPath(rel).is_absolute()
            or PureWindowsPath(rel).drive
            or rel.startswith(("/", "\\"))
        ):
            return None, self._reject(rel, "absolute path")
        parts = PurePosixPath(rel.replace("\\", "/")).parts
        if ".." in parts:
            return None, self._reject(rel, "parent traversal")
        try:
            real = os.path.realpath(os.path.join(self.base, rel))
            if os.path.commonpath([self.base, real]) != self.base:
                return None, self._reject(rel, "escapes the manifest directory")
            if not os.path.lexists(real):
                self.problems += 1
                return None, '<p class="box missing">MISSING: %s</p>' % self.esc(str(rel))
            if folder_ok and os.path.isdir(real):
                return real, None
            if not os.path.isfile(real):
                return None, self._reject(rel, "not a regular file")
        except (OSError, ValueError):
            return None, self._reject(rel, "unreadable path")
        self.used.add(real)
        return real, None

    def _reject(self, rel, why):
        self.problems += 1
        return '<p class="box rejected">REJECTED path: %s (%s)</p>' % (
            self.esc(str(rel)),
            self.esc(why),
        )

    def url_for(self, full):
        rel = os.path.relpath(full, self.out_dir)
        return html.escape(quote(rel.replace(os.sep, "/"), safe="/"), quote=True)

    # -- content -------------------------------------------------------
    def text_block(self, full):
        try:
            with open(full, "rb") as fh:
                data = fh.read(TEXT_LIMIT + 1 + (MASK_MARGIN if self.new else 0))
        except OSError:
            self.problems += 1
            return '<p class="box rejected">REJECTED path: unreadable file</p>'
        truncated = len(data) > TEXT_LIMIT
        if self.new:
            text = mask(data.decode("utf-8", errors="replace"))
            if len(data) > TEXT_LIMIT + MASK_MARGIN:
                # A secret cut by the end of what was read is not recognised, so never show that end.
                text = text[:-MASK_MARGIN]
            text = text.encode("utf-8")[:TEXT_LIMIT].decode("utf-8", errors="ignore")
        elif truncated:
            # incremental decoder drops a trailing partial character instead of splitting it
            dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
            text = dec.decode(data[:TEXT_LIMIT], final=False)
        else:
            text = data.decode("utf-8", errors="replace")
        out = "<pre>%s</pre>" % html.escape(text)
        if truncated:
            out += '<p class="box note">Output truncated at %d KB.</p>' % (TEXT_LIMIT // 1024)
        return out

    def item(self, item, label, extra=""):
        kind = item["kind"]
        caption = item.get("caption")
        cap = ("<figcaption>%s</figcaption>" % self.esc(caption) if caption else "") + extra
        head = "<h3>%s</h3>" % self.esc(label)
        if kind not in KINDS:
            self.problems += 1
            body = '<p class="box rejected">REJECTED kind: %s</p>' % self.esc(str(kind))
            return '<div class="col">%s<figure>%s%s</figure></div>' % (head, body, cap)
        full, err = self.resolve(item["path"])
        if err:
            body = err
        else:
            url = self.url_for(full)
            if kind == "image":
                body = '<img src="%s" alt="%s">' % (url, self.esc(caption or item["path"]))
            elif kind == "video":
                body = '<video controls src="%s"></video>' % url
            elif kind == "html":
                body = '<a href="%s">%s</a>' % (url, self.esc(item["path"]))
            else:
                body = self.text_block(full)
        return '<div class="col">%s<figure>%s%s</figure></div>' % (head, body, cap)

    def section(self, sec):
        parts = ["<section>", "<h2>%s</h2>" % self.esc(sec["title"])]
        if sec.get("notes"):
            parts.append('<p class="notes">%s</p>' % self.esc(sec["notes"]))
        cols = []
        if "before" in sec:
            cols.append(self.item(sec["before"], "Before"))
        if "after" in sec:
            cols.append(self.item(sec["after"], "After"))
        if cols:
            parts.append('<div class="cols">%s</div>' % "".join(cols))
        parts.append("</section>")
        return "".join(parts)

    def runs(self, runs):
        rows = []
        for r in runs:
            out = ""
            if r.get("output_path"):
                full, err = self.resolve(r["output_path"])
                body = err if err else self.text_block(full)
                out = "<details open><summary>output</summary>%s</details>" % body
            rows.append(
                "<tr><td>%s</td><td><code>%s</code></td>"
                '<td><span class="badge %s">%s</span></td><td>%s</td></tr>'
                % (
                    self.esc(r["label"]),
                    self.esc(r["command"]),
                    r["result"],
                    r["result"].upper(),
                    out,
                )
            )
        return (
            "<section><h2>Test runs</h2><table><thead><tr><th>Run</th><th>Command</th>"
            "<th>Result</th><th>Output</th></tr></thead><tbody>%s</tbody></table></section>"
            % "".join(rows)
        )

    # -- scenarios and tests -------------------------------------------
    def scenario(self, s, number):
        result, why, used = examine(self.base, s)
        self.used |= used
        if result == NOT_RUN:
            why = why + coverage_gaps(s.get("covered_by", []), self.index)
        self.scenarios.append((s, result, why))
        saw = s.get("saw", "") if not blank(s, "saw") else "Not run" if s.get("verdict") == "not_run" else "Nothing written down"
        facts = [("Expected", s["expect"]), ("Seen", saw)]
        if not blank(s, "reason"):
            facts.append(("Reason", s["reason"]))
        if s.get("covered_by"):
            facts.append(("Covered by", ", ".join(s["covered_by"])))
        parts = [
            '<article class="scenario" id="scenario-%d"><header><span class="badge %s">%s</span><h3>%s</h3></header>'
            % (number, RESULT_BADGES[result], result, self.esc(s["title"])),
            '<p class="caption">%s</p>' % self.esc(" \u00b7 ".join(x for x in (s["id"], s.get("source", "")) if x)),
            "<dl>%s</dl>" % "".join("<dt>%s</dt><dd>%s</dd>" % (k, self.esc(v)) for k, v in facts),
        ]
        if why:
            parts.append('<ul class="reasons %s">%s</ul>' % (
                RESULT_BADGES[result], "".join("<li>%s</li>" % self.esc(w) for w in why)))
        if s.get("evidence"):
            parts.append('<div class="cols">%s</div>' % "".join(
                self.item(ev, ev["path"], self.checks(ev)) for ev in s["evidence"]))
        return "".join(parts) + "</article>"

    def checks(self, ev):
        rules = ["must contain \u201c%s\u201d" % n for n in ev.get("contains", [])]
        rules += ["must not contain \u201c%s\u201d" % n for n in ev.get("absent", [])]
        return '<p class="caption">Checked by script: %s</p>' % self.esc("; ".join(rules)) if rules else ""

    def refused(self, path, why):
        self.problems += 1
        return '<p class="box rejected">REJECTED report: %s (%s)</p>' % (self.esc(path), self.esc(why))

    def report_files(self, path):
        """Return ([(shown path, full path)], error box). A folder stands for the *.xml files in it."""
        full, err = self.resolve(path, folder_ok=True)
        if err or not os.path.isdir(full):
            return [] if err else [(path, full)], err or ""
        try:
            names = sorted(n for n in os.listdir(full) if n.lower().endswith(".xml"))
        except OSError:
            return [], self.refused(path, "the folder can't be read")
        if not names:
            return [], self.refused(path, "the folder has no .xml file")
        if len(names) > FOLDER_FILES:
            return [], self.refused(path, "the folder has over %d .xml files" % FOLDER_FILES)
        files, boxes = [], []
        for name in names:
            shown = path.rstrip("/") + "/" + name
            file, err = self.resolve(shown)
            if err:
                boxes.append(err)
            else:
                files.append((shown, file))
        if sum(os.path.getsize(f) for _, f in files) > REPORT_LIMIT:
            return [], self.refused(path, "its reports are over %d MB together" % (REPORT_LIMIT // (1024 * 1024)))
        return files, "".join(boxes)

    def load_tests(self, path):
        """Return (tests, [(path, failures it counts but does not list)], error boxes)."""
        files, boxes = self.report_files(path)
        tests, hollow = [], []
        for shown, full in files:
            try:
                root = read_xml(full)
                found = read_tests(root, TESTS_LIMIT - len(tests))
            except ReportError as e:
                boxes += self.refused(shown, str(e))
                continue
            counted = counted_failures(root)
            if counted and not any(t["reported_bad"] for t in found):
                hollow.append((shown, counted))
            tests += found
        return tests, hollow, boxes

    def report(self, entry):
        before = self.problems
        parts = ['<div class="report"><h3>%s</h3>' % self.esc(entry["label"])]
        tests, gone = [], []
        if "raw" in entry:
            full, err = self.resolve(entry["raw"])
            parts.append('<p class="caption">This is the runner\'s own output. It is not machine-read, so the '
                         "totals do not include it.</p>")
            parts.append(err or self.text_block(full))
            if entry.get("exit_code"):
                parts.append(self.refused(entry["raw"], "the runner exited %d" % entry["exit_code"]))
        else:
            tests, hollow, err = self.load_tests(entry["report"])
            parts.append(err)
            if not err and not tests:
                parts.append(self.refused(entry["report"], "it lists no tests"))
            for shown, count in hollow:
                parts.append(self.refused(shown, "it counts %d failure%s but lists none" % (count, "" if count == 1 else "s")))
            if entry.get("exit_code") and self.problems == before and not any(t["status"] == "Failed" for t in tests):
                parts.append(self.refused(
                    entry["report"], "the runner exited %d but the report lists no failure" % entry["exit_code"]))
            unknown = "there is no report from the base commit"
            if "base_report" in entry:
                base_tests, _, base_err = self.load_tests(entry["base_report"])
                parts.append(base_err)
                unknown = "the report from the base commit can't be used" if base_err else ""
                if not base_err:
                    gone = mark_new(tests, base_tests)
            if tests:
                parts.append('<p class="caption">%s</p>' % count_tests(tests))
                if unknown:
                    parts.append('<p class="caption">%s</p>' % html.escape(
                        "Which tests are new isn't known: %s." % unknown))
                parts.append(self.test_groups(tests))
            if gone:
                parts.append('<details class="group" open><summary>Removed since the base commit (%d)</summary>'
                             '<ul class="tests">%s</ul></details>' % (len(gone), "".join(
                                 '<li><span class="name">%s</span> <span class="where">%s</span></li>'
                                 % (self.esc(name), self.esc(where)) for where, name in gone)))
        self.reports.append({"label": entry["label"], "tests": tests, "problems": self.problems - before,
                             "raw": "raw" in entry, "gone": len(gone)})
        return "".join(parts) + "</div>"

    def test_groups(self, tests):
        out = []
        for title, chosen in (
            ("Failed", [t for t in tests if t["status"] == "Failed"]),
            ("Skipped", [t for t in tests if t["status"] == "Skipped"]),
            ("New and passed", [t for t in tests if t["status"] == "Passed" and t["new"]]),
            ("Passed", [t for t in tests if t["status"] == "Passed" and not t["new"]]),
        ):
            if chosen:
                is_open = title == "Failed" or len(chosen) <= FOLD_ABOVE
                out.append('<details class="group"%s><summary>%s (%d)</summary><ul class="tests">%s</ul></details>' % (
                    " open" if is_open else "", title, len(chosen),
                    "".join(self.test_row(t, i < FULL_MESSAGES) for i, t in enumerate(chosen))))
        return "".join(out)

    def test_row(self, t, in_full):
        parts = ['<li class="test"><span class="badge %s">%s</span><span class="name">%s</span>' % (
            STATUS_BADGES[t["status"]], t["status"], self.esc(t["name"]))]
        if t["where"]:
            parts.append('<span class="where">%s</span>' % self.esc(t["where"]))
        if t["new"] is not None:
            parts.append('<span class="tag %s">%s</span>' % (("new", "New") if t["new"] else ("old", "Existing")))
        # Mask before cutting, so half a secret can't slip through.
        message = mask(t["message"])
        limit = MESSAGE_LIMIT if in_full or t["status"] != "Failed" else 200
        if len(message) > limit:
            message = message[:limit] + "\n... cut, the rest is in the report"
        if t["status"] == "Skipped":
            parts.append("<p>%s</p>" % html.escape(message or "No reason in the report"))
        elif message:
            parts.append("<details open><summary>%s</summary><pre>%s</pre></details>" % (t["kind"], html.escape(message)))
        return "".join(parts) + "</li>"

    def all_tests(self):
        return [t for r in self.reports for t in r["tests"]]

    def overview(self):
        """Totals, then everything that failed or is a gap, worst first."""
        results = Counter(result for _, result, _ in self.scenarios)
        statuses = Counter(t["status"] for t in self.all_tests())
        out = ['<section class="overview"><h2>Overview</h2>']
        for title, badges, counts in (("Scenarios", RESULT_BADGES, results), ("Tests", STATUS_BADGES, statuses)):
            if counts:
                out.append('<h3>%s</h3><ul class="totals">%s</ul>' % (title, "".join(
                    '<li class="%s"><b>%d</b> %s</li>' % (badges[k], counts[k], k) for k in badges if counts[k])))
        if statuses:
            out.append('<p class="caption">%s</p>' % count_tests(self.all_tests()))
        lines = []
        for wanted in RESULT_BADGES:
            if wanted == NOT_RUN:  # real failures, in tests or files, come before gaps
                lines.extend(self.file_and_test_lines())
            for number, (s, result, why) in enumerate(self.scenarios, 1):
                if result != wanted or result == PASSED or (result == NOT_RUN and not why):
                    continue
                more = [s["saw"]] if s.get("verdict") == "fail" and not blank(s, "saw") else []
                more += [s["reason"]] if not blank(s, "reason") else []
                lines.append('<li><span class="badge %s">%s</span> <a href="#scenario-%d">%s</a><p>%s</p></li>' % (
                    RESULT_BADGES[result], result, number, self.esc(s["title"]),
                    self.esc(". ".join(x.strip().rstrip(".") for x in why + more))))
        for r in self.reports:
            if r["gone"]:
                lines.append('<li><span class="badge warn">Removed</span> <a href="#tests">%s: %d test%s in the base '
                             "commit %s gone</a></li>" % (self.esc(r["label"]), r["gone"], "" if r["gone"] == 1 else "s",
                                                          "is" if r["gone"] == 1 else "are"))
            if r["raw"] and not r["problems"]:
                lines.append('<li><span class="badge warn">Not read</span> <a href="#tests">%s: not machine-read, '
                             "check it by eye</a></li>" % self.esc(r["label"]))
        if lines:
            out.append('<h3>Needs attention</h3><ul class="attention">%s</ul>' % "".join(lines))
        else:
            out.append('<p class="caption">Nothing failed and there are no gaps.</p>')
        return "".join(out) + "</section>"

    def file_and_test_lines(self):
        lines = []
        for r in self.reports:
            failed = sum(t["status"] == "Failed" for t in r["tests"])
            if failed:
                lines.append('<li><span class="badge fail">Failed</span> <a href="#tests">%s: %d test%s failed</a></li>' % (
                    self.esc(r["label"]), failed, "" if failed == 1 else "s"))
            if r["problems"]:
                lines.append('<li><span class="badge fail">Report</span> <a href="#tests">%s: the test report '
                             "can't be used as proof</a></li>" % self.esc(r["label"]))
        others = self.problems - sum(r["problems"] for r in self.reports)
        if others:
            lines.append('<li><span class="badge fail">Files</span> %d missing or rejected, marked on the page</li>' % others)
        lines.extend('<li><span class="badge warn">Run</span> Run failed: %s. Expected if it shows the state before '
                     "the fix.</li>" % self.esc(label) for label in self.failed_runs)
        return lines

    def not_proven(self):
        """What --strict refuses."""
        return bool(
            self.problems
            or any(result in NOT_PROVEN or NO_REASON in why for _, result, why in self.scenarios)
            or any(t["status"] == "Failed" for t in self.all_tests())
        )

    def summary_line(self):
        parts = []
        if self.scenarios:
            results = Counter(result for _, result, _ in self.scenarios)
            parts.append("%d scenario%s: %s" % (
                len(self.scenarios), "" if len(self.scenarios) == 1 else "s",
                ", ".join("%d %s" % (results[k], k.lower()) for k in RESULT_BADGES if results[k])))
        if self.all_tests():
            parts.append(count_tests(self.all_tests()))
        gaps = []
        for s, result, why in self.scenarios:
            if result == UNCLEAR:
                gaps.append("%s (unclear)" % one_line(s["id"]))
            elif result == NOT_RUN:
                gaps.append("%s (not run live, %s)" % (
                    one_line(s["id"]), "no test covers it" if any(w.startswith("Gap: ") for w in why) else "covered by a test"))
        if gaps:
            parts.append("gaps: " + ", ".join(gaps))
        if self.failed_runs:
            parts.append("%d run%s failed" % (len(self.failed_runs), "" if len(self.failed_runs) == 1 else "s"))
        gone = sum(r["gone"] for r in self.reports)
        if gone:
            parts.append("%d removed since the base commit" % gone)
        unread = sum(r["raw"] for r in self.reports)
        if unread:
            parts.append("%d test output%s not machine-read" % (unread, "" if unread == 1 else "s"))
        if self.problems:
            parts.append("%d missing or rejected" % self.problems)
        return "; ".join(parts)

    def new_parts(self, m):
        """Return (what goes before the sections, what goes after them)."""
        reports = "".join(self.report(t) for t in m.get("tests", []))  # first: scenarios name covering tests
        self.index = TestIndex(self.all_tests()) if self.all_tests() else None
        cards = "".join(self.scenario(s, n) for n, s in enumerate(m.get("scenarios", []), 1))
        return (
            "<section><h2>Scenarios</h2>%s</section>" % cards if cards else "",
            '<section id="tests"><h2>Tests</h2>%s</section>' % reports if reports else "",
        )

    def page(self, m):
        body = [
            '<p class="feature">%s</p>' % self.esc(m["feature"]),
            "<h1>%s</h1>" % self.esc(m["title"]),
            '<p class="summary">%s</p>' % self.esc(m["summary"]),
        ]
        scenarios, tests = self.new_parts(m) if self.new else ("", "")
        shown = [self.section(s) for s in m.get("sections", [])] + [tests]
        if m.get("runs"):
            shown.append(self.runs(m["runs"]))
        self.failed_runs = [r["label"] for r in m.get("runs", []) if r["result"] == "fail"]
        if self.new:  # built last, because it counts every problem on the page
            body.append(self.overview())
        body.extend([scenarios] + shown)
        return (
            "<!DOCTYPE html>\n"
            '<html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            "<title>%s</title><style>%s</style></head>\n<body><main>%s</main></body></html>\n"
            % (self.esc(m["title"]), _CSS + (_NEW_CSS if self.new else ""), "".join(body))
        )


# -- manifest validation ----------------------------------------------
def _req_str(d, key, where):
    if not isinstance(d.get(key), str):
        raise ManifestError("%s.%s must be a string" % (where, key))
    return d[key]


def _opt_str(d, key, where):
    if key in d and not isinstance(d[key], str):
        raise ManifestError("%s.%s must be a string" % (where, key))


def _opt_strs(d, key, where):
    values = d.get(key, [])
    if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
        raise ManifestError("%s.%s must be a list of non-empty strings" % (where, key))
    return values


def _check_item(it, w):
    if not isinstance(it, dict):
        raise ManifestError("%s must be an object" % w)
    _req_str(it, "kind", w)
    _req_str(it, "path", w)
    _opt_str(it, "caption", w)


def uses_new_fields(m):
    return bool(m.get("scenarios") or m.get("tests"))


def _validate_new(m):
    seen = set()
    for i, s in enumerate(m.get("scenarios", [])):
        where = "scenarios[%d]" % i
        if not isinstance(s, dict):
            raise ManifestError("%s must be an object" % where)
        for key in ("id", "title", "expect"):
            _req_str(s, key, where)
        for key in ("source", "saw", "reason", "expect_sha256"):
            _opt_str(s, key, where)
        if blank(s, "id") or s["id"] in seen:
            raise ManifestError("%s.id must be unique and not empty" % where)
        seen.add(s["id"])
        if "verdict" in s and s["verdict"] not in VERDICTS:
            raise ManifestError("%s.verdict must be one of %s, or left out" % (where, "|".join(VERDICTS)))
        _opt_strs(s, "covered_by", where)
        if not isinstance(s.get("evidence", []), list):
            raise ManifestError("%s.evidence must be a list" % where)
        for j, ev in enumerate(s.get("evidence", [])):
            w = "%s.evidence[%d]" % (where, j)
            _check_item(ev, w)
            _opt_str(ev, "sha256", w)
            rules = _opt_strs(ev, "contains", w) + _opt_strs(ev, "absent", w)
            if rules and ev["kind"] != "text":
                raise ManifestError("%s: contains and absent only work on text evidence" % w)
    for i, t in enumerate(m.get("tests", [])):
        where = "tests[%d]" % i
        if not isinstance(t, dict):
            raise ManifestError("%s must be an object" % where)
        _req_str(t, "label", where)
        for key in ("report", "base_report", "raw"):
            _opt_str(t, key, where)
        if ("report" in t) == ("raw" in t) or ("base_report" in t and "raw" in t):
            raise ManifestError("%s needs a report (and maybe a base_report), or raw" % where)
        if type(t.get("exit_code", 0)) is not int:
            raise ManifestError("%s.exit_code must be a whole number" % where)
    json.dumps(m, ensure_ascii=False).encode("utf-8")  # text that can't be written is a ValueError


def validate(m):
    if not isinstance(m, dict):
        raise ManifestError("manifest must be a JSON object")
    for key in ("feature", "title", "summary"):
        _req_str(m, key, "manifest")
    for key in ("scenarios", "tests"):
        if not isinstance(m.get(key, []), list):
            raise ManifestError("manifest.%s must be a list" % key)
    new = uses_new_fields(m)
    for key in ("sections", "runs"):
        if not isinstance(m.get(key, [] if new else None), list):
            raise ManifestError("manifest.%s must be a list" % key)
    if not new and not m["sections"] and not m["runs"]:
        raise ManifestError("empty manifest: needs at least one section or run")
    for i, s in enumerate(m.get("sections", [])):
        where = "sections[%d]" % i
        if not isinstance(s, dict):
            raise ManifestError("%s must be an object" % where)
        _req_str(s, "title", where)
        _opt_str(s, "notes", where)
        for side in ("before", "after"):
            if side in s:
                _check_item(s[side], "%s.%s" % (where, side))
    for i, r in enumerate(m.get("runs", [])):
        where = "runs[%d]" % i
        if not isinstance(r, dict):
            raise ManifestError("%s must be an object" % where)
        _req_str(r, "label", where)
        _req_str(r, "command", where)
        if r.get("result") not in RESULTS:
            raise ManifestError("%s.result must be one of pass|fail|info" % where)
        _opt_str(r, "output_path", where)
    if new:
        _validate_new(m)


def load(path):
    with open(path, encoding="utf-8") as fh:
        m = json.load(fh)
    validate(m)
    return m


def fail(message):
    print("proof_pack: %s" % message, file=sys.stderr)
    return 2


# -- recording a verdict ----------------------------------------------
@contextlib.contextmanager
def locked(folder):
    """Let one --record at a time change the manifest, so that parallel ones aren't lost."""
    if fcntl is None:
        yield
        return
    fd = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def record(args):
    """Write a verdict, and what each evidence file looked like, into the manifest."""
    if args.verdict not in VERDICTS:
        return fail("--record needs --verdict, one of %s" % "|".join(VERDICTS))
    if args.out or args.strict:
        return fail("--record does not build a page: leave out --out and --strict")
    path = os.path.realpath(args.manifest)
    base = os.path.dirname(os.path.abspath(args.manifest))
    try:
        with locked(os.path.dirname(path)):
            m = load(path)
            s = next((x for x in m.get("scenarios", []) if x["id"] == args.record), None)
            if s is None:
                return fail("no scenario has the id %s" % one_line(args.record))
            s["verdict"] = args.verdict
            s["expect_sha256"] = fingerprint(s["expect"])
            for key in ("saw", "reason"):
                if getattr(args, key) is not None:
                    s[key] = getattr(args, key)
            if args.verdict in ("unclear", "not_run") and blank(s, "reason"):
                return fail("%s needs --reason" % args.verdict)
            if args.verdict == "pass" and (blank(s, "saw") or not s.get("evidence")):
                return fail("a pass needs --saw and at least one evidence item")
            files = Renderer(base, base)
            for ev in s.get("evidence", []):
                full, err = files.resolve(ev["path"])
                if not err and ev["kind"] in KINDS:
                    ev["sha256"] = scan(full, [])[0]
                elif args.verdict == "pass":
                    return fail("evidence %s is missing or not allowed" % one_line(ev["path"]))
                else:
                    ev.pop("sha256", None)
            validate(m)
            write_atomic(path, json.dumps(m, indent=2, ensure_ascii=False) + "\n")
    except (OSError, ValueError, ManifestError) as e:
        return fail("cannot record: %s" % str(e).splitlines()[0])
    result, why, _ = examine(base, s)
    sys.stdout.reconfigure(errors="backslashreplace")
    print(one_line("recorded %s: %s%s" % (s["id"], result, " (%s)" % "; ".join(why) if why else "")))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Build a self-contained HTML proof pack.")
    ap.add_argument("manifest")
    ap.add_argument("--out")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--record", metavar="SCENARIO_ID", help="write a verdict into the manifest")
    ap.add_argument("--verdict", help="with --record: %s" % ", ".join(VERDICTS))
    ap.add_argument("--saw", help="with --record: what you saw in the evidence")
    ap.add_argument("--reason", help="with --record: why it is unclear or was not run")
    args = ap.parse_args(argv)
    if args.record is not None:
        return record(args)
    if (args.verdict, args.saw, args.reason) != (None, None, None):
        return fail("--verdict, --saw and --reason only work with --record")

    try:
        m = load(args.manifest)
    except (OSError, ValueError, ManifestError) as e:
        return fail("invalid manifest: %s" % str(e).splitlines()[0])

    base = os.path.dirname(os.path.abspath(args.manifest))
    out = os.path.abspath(args.out) if args.out else os.path.join(base, "index.html")
    r = Renderer(base, os.path.dirname(out), uses_new_fields(m))
    page = r.page(m)
    protected = {os.path.realpath(args.manifest)} | r.used
    if os.path.realpath(out) in protected or (r.new and is_one_of(out, protected)):
        return fail("--out would overwrite the manifest or an evidence file")
    try:
        write_atomic(out, page)
    except OSError as e:
        return fail("cannot write output: %s" % e.strerror)
    print(out)
    if r.new:
        refused = args.strict and r.not_proven()
        print("proof_pack: %s%s" % (r.summary_line(), "; not proven" if refused else ""), file=sys.stderr)
        return 1 if refused else 0
    if args.strict and r.problems:
        print("proof_pack: %d MISSING/REJECTED item(s)" % r.problems, file=sys.stderr)
        return 1
    return 0


def is_one_of(path, others):
    """Same file under another spelling, such as Manifest.json on a Mac."""
    return os.path.exists(path) and any(os.path.exists(o) and os.path.samefile(path, o) for o in others)


def write_atomic(path, text):
    """Write text as UTF-8 via a temp file in the same dir + os.replace."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".proof_pack_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


if __name__ == "__main__":
    sys.exit(main())
