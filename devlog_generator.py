#!/usr/bin/env python3
"""
Devlog generator - scans your GitHub repos for devlog files/folders (or a single
"journal" file), splits them into separate logs, and writes HTML pages in the same
format as your portfolio into ./output. It never touches your website files:
you copy what you want from ./output yourself.

Usage:
  python devlog_generator.py                      # scan GitHub user from config below
  python devlog_generator.py --user SomeUser
  python devlog_generator.py --local ./some_dir   # test on a local folder (no GitHub)
  python devlog_generator.py --no-ai              # skip the AI cleanup step

Environment variables (never put keys in this file):
  DEEPSEEK_API_KEY   key for the AI cleanup step (optional)
  GITHUB_TOKEN       optional, raises GitHub rate limits / allows private repos
  AI_BASE_URL        default https://api.deepseek.com
  AI_MODEL           default deepseek-chat
"""
import argparse, html, itertools, json, os, re, sys, urllib.parse, urllib.request, urllib.error
from pathlib import Path

DEFAULT_USER = "MustafaBerisha-Quetzal"
OUT_DIR = Path("output")

# ---------------------------------------------------------------- name matching
def build_name_variants():
    """Generate the many spellings a devlog folder/file might have."""
    firsts = ["dev", "developer", "development", "build", "progress", "work", "project",
              "coding", "engineering", "hardware", "making", "daily", "weekly", "session",
              "tech", "my dev", "my"]
    seconds = ["log", "journal", "diary", "notes", "updates", "history", "timeline",
               "blog", "entries", "record", "report", "progress"]
    seps = ["", "-", "_", " ", "."]
    out = set()
    for a, b, sep in itertools.product(firsts, seconds, seps):
        a2 = a.replace(" ", sep)
        out.add(a2 + sep + b)
        out.add(a2 + sep + (b if b.endswith("s") else b + "s"))
    out.update(["journal", "journals", "logs", "devlogs", "diary", "worklog", "devlog",
                "dlogs", "d-logs", "dev-lgs", "devlgs", "changelog", "change-log", "changelogs",
                "notes", "updates", "progress", "blog"])
    return out

VARIANTS = build_name_variants()
norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())
NORM_VARIANTS = {norm(v) for v in VARIANTS}

def is_devlog_name(name: str) -> bool:
    stem = norm(Path(name).stem)
    return stem in NORM_VARIANTS or stem.startswith(("devlog", "developerlog", "journal"))

def is_journal_file(name: str) -> bool:
    return norm(Path(name).stem) in {"journal", "journals", "devjournal", "developerjournal", "diary"}

# ---------------------------------------------------------------- GitHub access
def http_get(url, accept=None):
    headers = {"User-Agent": "devlog-generator"}
    if accept: headers["Accept"] = accept
    tok = os.environ.get("GITHUB_TOKEN")
    if tok and "github" in url: headers["Authorization"] = f"Bearer {tok}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
        return r.read().decode("utf-8", "replace")

def github_repos(user):
    repos, page = [], 1
    while True:
        batch = json.loads(http_get(f"https://api.github.com/users/{user}/repos?per_page=100&page={page}"))
        repos += batch
        if len(batch) < 100: return [r for r in repos if not r.get("fork")]
        page += 1

TEXT_EXT = {".md", ".markdown", ".txt", ".html", ".htm", ""}

def repo_devlog_files(repo):
    """Yield (path, text) of every devlog file in a repo."""
    full, branch = repo["full_name"], repo["default_branch"]
    tree = json.loads(http_get(f"https://api.github.com/repos/{full}/git/trees/{branch}?recursive=1"))
    for node in tree.get("tree", []):
        if node["type"] != "blob": continue
        parts = node["path"].split("/")
        in_devlog_dir = any(is_devlog_name(p) for p in parts[:-1])
        if (in_devlog_dir or is_devlog_name(parts[-1])) and Path(parts[-1]).suffix.lower() in TEXT_EXT:
            if parts[-1].lower() in {"readme.md", "license"}: continue
            url = f"https://raw.githubusercontent.com/{full}/{branch}/{urllib.parse.quote(node['path'])}"
            try:
                yield node["path"], http_get(url)
            except Exception as e:
                print(f"  ! skipped {full}/{node['path']}: {e}", file=sys.stderr)

def local_devlog_files(root):
    root = Path(root)
    for p in sorted(root.rglob("*")):
        if not p.is_file(): continue
        rel = p.relative_to(root).parts
        if (any(is_devlog_name(x) for x in rel[:-1]) or is_devlog_name(rel[-1])) \
                and p.suffix.lower() in TEXT_EXT and rel[-1].lower() != "readme.md":
            yield "/".join(rel), p.read_text("utf-8", "replace")

# ---------------------------------------------------------------- splitting logs
HEADING = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:dev\s*_?\s*log|developer\s*_?\s*log|journal\s*entry|entry|log|session|day)"
    r"\s*[_#\-:.]*\s*(\d+)\b[^\n]*$", re.I | re.M)
DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")

def split_journal(text):
    """Split one big journal into [(number, body)] on 'Devlog 1', 'Dev log #2' ... headings."""
    marks = list(HEADING.finditer(text))
    if not marks: return []
    entries = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        entries.append((int(m.group(1)), text[m.start():end].strip()))
    return entries

def collect_logs(files):
    """files: [(path, text)] -> sorted [(number, body)]."""
    logs = []
    for path, text in files:
        parts = split_journal(text)
        if parts and (is_journal_file(path.split("/")[-1]) or len(parts) > 1):
            logs += parts
        else:  # one file == one log; number from filename if it has one
            m = re.search(r"(\d+)", Path(path).stem)
            logs.append((int(m.group(1)) if m else None, text.strip()))
    numbered = [l for l in logs if l[0] is not None]
    unnumbered = [l for l in logs if l[0] is None]
    n = max([x[0] for x in numbered], default=0)
    for _, body in unnumbered:
        n += 1; numbered.append((n, body))
    seen, out = set(), []
    for num, body in sorted(numbered, key=lambda x: x[0]):
        if num not in seen: seen.add(num); out.append((num, body))
    return out

# ---------------------------------------------------------------- AI cleanup
AI_PROMPT = ("You tidy a hobbyist hardware/software developer log. Keep the author's voice, wording "
             "and all facts. Only fix spelling/grammar and put each idea on its own line. Do NOT add "
             "new content. Keep any line containing an image (starting with ![ or <img) EXACTLY as is. "
             "Remove the heading line (e.g. 'Devlog 3'). Output plain text only, no markdown fences.")

def ai_clean(body):
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key: return body
    base = os.environ.get("AI_BASE_URL", "https://api.deepseek.com").rstrip("/")
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps({"model": os.environ.get("AI_MODEL", "deepseek-chat"), "temperature": 0.2,
                         "messages": [{"role": "system", "content": AI_PROMPT},
                                      {"role": "user", "content": body}]}).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "devlog-generator/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.loads(r.read())["choices"][0]["message"]["content"].strip() or body
    except Exception as e:
        print(f"  ! AI step failed ({e}); using original text", file=sys.stderr)
        return body

# ---------------------------------------------------------------- HTML output (your format)
CSS_BASE = """      body {
        background-color: #f8f4e3;
        color: #0571d3;
      }
       img {
display:block;
margin-left:auto;
margin-right:auto;
max-width: 100%;
height: auto;
       }"""

BTN = """.button%d {
display: inline-block;
text-decoration: none;
text-align: center;
cursor: pointer;
padding: 12px 28px;
font-family: Georgia, 'Times New Roman', Times, serif;
font-size: 30px;
font-weight: 400;
background-color: #f8f4e3;
color: #0571d3;
box-shadow: 0 %dpx 6px %s;
border-radius: 8px;
}
"""
LAYOUT = """.Buttonlayout {
box-shadow: #b0ada1;
background-color: #e7e3d6;
padding: 20px;
margin-top: 30px;
border-radius: 8px;
max-width: 450px;
}"""

IMG_MD = re.compile(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)")
IMG_HTML = re.compile(r"<img\b[^>]*?src=\"(https?://[^\"]+)\"[^>]*>", re.I)

def body_to_html(body):
    lines = []
    for line in body.splitlines():
        m = IMG_MD.search(line) or IMG_HTML.search(line)
        if m:
            src = m.group(2) if m.re is IMG_MD else m.group(1)
            lines.append(f'<img alt="image" src="{html.escape(src, quote=True)}" />')
        else:
            line = re.sub(r"^\s*#{1,6}\s*", "", line)  # drop markdown heading marks
            lines.append(html.escape(line.strip()) if line.strip() else "")
    out = " <br />\n      ".join(lines)
    return re.sub(r"(<br />\s*){3,}", "<br />\n      <br />\n      ", out)

def log_page(num, date, body):
    return f"""<!DOCTYPE html>
<html lang="en-US">
  <head>
    <style>
{CSS_BASE}
      </style>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width" />
    <br />
    <img src="LOGO.png" />
    <br />
    <a class="button" href="index.html">Back to homepage</a>
    <br />
    <h3>
      Dev log #{num} <br />
      {html.escape(date)} <br />
      {body_to_html(body)}
    </h3>
  </head>
</html>
"""

def project_page(proj, nums):
    css = BTN % (1, 4, "#908d83") + "".join(BTN % (i + 2, 2, "#f8f4e3") for i in range(len(nums)))
    links = "\n    <br />\n    <br />\n".join(
        f'    <a class="button{i+2}" href="DLOGS.{proj}.d{n}.html">{n}. Developer Log</a>'
        for i, n in enumerate(nums))
    return f"""<!DOCTYPE html>
<html lang="en-US">
  <head>
    <style>
{CSS_BASE}
{css}
{LAYOUT}
      </style>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width,initial-scale=1" />
    <br />
    <img src="LOGO.png" />
    <br />
    <a class="button1" href="DLOGS.html">Back to projects</a>
    <br />
    <br />
    <div class="Buttonlayout">
{links}
    </div>
  </head>
</html>
"""

# ---------------------------------------------------------------- main
def slug(name): return re.sub(r"[^A-Za-z0-9]+", "", name) or "project"

def process_project(name, files, use_ai):
    logs = collect_logs(files)
    if not logs: return None
    proj = slug(name)
    OUT_DIR.mkdir(exist_ok=True)
    nums = []
    for num, body in logs:
        date = (DATE.search(body) or [None, "no date"])[1] if DATE.search(body) else "no date"
        body = re.sub(r"^\s*#*\s*" + re.escape(date) + r"\s*$", "", body, count=1, flags=re.M) if date != "no date" else body
        text = ai_clean(body) if use_ai else body
        # strip the heading line from raw text too (AI is told to; do it for the non-AI path)
        if not use_ai: text = HEADING.sub("", text, count=1).strip()
        (OUT_DIR / f"DLOGS.{proj}.d{num}.html").write_text(log_page(num, date, text), "utf-8")
        nums.append(num)
    (OUT_DIR / f"DLOGS.{proj}.html").write_text(project_page(proj, nums), "utf-8")
    print(f"  {name}: {len(nums)} logs -> DLOGS.{proj}.html")
    return proj, name

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default=DEFAULT_USER)
    ap.add_argument("--local", help="scan a local folder instead of GitHub (one subfolder = one project)")
    ap.add_argument("--no-ai", action="store_true")
    ap.add_argument("--out", default="output", help="output folder (use . to write straight into your site)")
    a = ap.parse_args()
    global OUT_DIR
    OUT_DIR = Path(a.out)
    use_ai = not a.no_ai and bool(os.environ.get("DEEPSEEK_API_KEY"))
    print(f"{len(VARIANTS)} devlog name variants recognised; AI cleanup: {'on' if use_ai else 'off'}")
    done = []
    if a.local:
        for d in sorted(p for p in Path(a.local).iterdir() if p.is_dir()):
            r = process_project(d.name, list(local_devlog_files(d)), use_ai)
            if r: done.append(r)
    else:
        for repo in github_repos(a.user):
            try: files = list(repo_devlog_files(repo))
            except Exception as e: print(f"  skip {repo['name']}: {e}"); continue
            r = process_project(repo["name"], files, use_ai)
            if r: done.append(r)
    # snippet for your DLOGS.html project list (paste manually)
    snippet = "\n    <br />\n    <br />\n".join(
        f'    <a class="button2" href="DLOGS.{p}.html">{n}</a>' for p, n in done)
    (OUT_DIR / "DLOGS_buttons_snippet.html").write_text(snippet + "\n", "utf-8")
    page = OUT_DIR / "DLOGS.html"  # auto-fill the project list if you add these two markers to DLOGS.html
    if page.exists():
        t = page.read_text("utf-8")
        new = re.sub(r"(<!--DEVLOGS-START-->).*?(<!--DEVLOGS-END-->)", lambda m: m.group(1) + "\n" + snippet + "\n" + m.group(2), t, flags=re.S)
        if new != t: page.write_text(new, "utf-8"); print("Updated project list in DLOGS.html")
    print(f"Done. Open ./{OUT_DIR}/ and copy over what you want.")

if __name__ == "__main__":
    main()
