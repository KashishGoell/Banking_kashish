"""Render docs/evidence/checklist/*.txt (real command output) as terminal-style PNG screenshots.

  docker run --rm -v "<repo>:/repo" mcr.microsoft.com/playwright/python:v1.49.0-noble \
    sh -c "pip install -q playwright==1.49.0 && python /repo/scripts/render_terminal.py"
"""
import html
from pathlib import Path

from playwright.sync_api import sync_playwright

DIR = Path("/repo/docs/evidence/checklist")

TEMPLATE = """<html><head><meta charset="utf-8"><style>
body{{margin:0;background:#0d1117;font:13.5px/1.45 'Cascadia Code',Consolas,'DejaVu Sans Mono',monospace;color:#d6deeb}}
.win{{margin:24px;border-radius:12px;overflow:hidden;border:1px solid #30363d;box-shadow:0 20px 50px rgba(0,0,0,.5)}}
.bar{{background:#161b22;padding:10px 14px;display:flex;align-items:center;gap:8px;border-bottom:1px solid #30363d}}
.d{{width:12px;height:12px;border-radius:50%}} .t{{color:#8b949e;margin-left:10px;font:600 13px system-ui}}
.title{{background:#1f2440;color:#c9b8ff;padding:12px 18px;font:700 16px system-ui;border-bottom:1px solid #30363d}}
pre{{margin:0;padding:16px 18px;white-space:pre-wrap;word-break:break-word;background:#0d1117}}
.cmd{{color:#7ee787;font-weight:700}} .ok{{color:#56d364}} .bad{{color:#ff7b72}}
</style></head><body><div class="win"><div class="bar"><span class="d" style="background:#ff5f57"></span><span class="d" style="background:#febc2e"></span>
<span class="d" style="background:#28c840"></span><span class="t">Aurora Bank - milestone2 (PowerShell / Git Bash)</span></div>
<div class="title">Checklist: {title}</div><pre>{body}</pre></div></body></html>"""


def colour(line: str) -> str:
    esc = html.escape(line)
    if line.startswith("$ "):
        return f'<span class="cmd">{esc}</span>'
    if "[PASS]" in line or line.startswith("OK:") or "passed" in line:
        return f'<span class="ok">{esc}</span>'
    if "[FAIL]" in line or "ERROR" in line:
        return f'<span class="bad">{esc}</span>'
    return esc


with sync_playwright() as p:
    browser = p.chromium.launch()
    page = browser.new_page(viewport={"width": 1500, "height": 900})
    for txt in sorted(DIR.glob("*.txt")):
        lines = txt.read_text(encoding="utf-8", errors="replace").splitlines()
        title = lines[0].lstrip("# ").strip() if lines else txt.stem
        body = "\n".join(colour(l) for l in lines[2:])
        page.set_content(TEMPLATE.format(title=html.escape(title), body=body))
        page.screenshot(path=str(txt.with_suffix(".png")), full_page=True)
        print("rendered", txt.with_suffix(".png").name)
    browser.close()
