"""Check that mail HTML fits a phone screen at Android's larger font sizes (report design §46, BUG-2026-012).

Gmail on Android scales every font in a mail by the system font size. A run of text that may not wrap then widens the
whole letter past the screen, and every card is cut at its right edge. This opens each file in headless Chrome with its
body pinned to a phone's width (headless Chrome on Windows will not open narrower than about 500px) and every font size
scaled, prints the width the content takes, and names the deepest elements wider than the space they have.

usage: .\\.venv\\Scripts\\python.exe scripts\\phone_fit.py <mail.html> [<mail.html> ...]

A development check, not part of the unit suite: it starts Chrome. Exit 1 when a file is wider than a phone at any
setting. Write a letter to a file first, e.g. `smith report preview --out ...`.
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import unquote

CHROME = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
# (mail width in CSS px, font scale): a 411dp phone leaves Gmail about 360px, a 360dp phone about 320px; Samsung's
# font size steps reach 1.3 to 1.5. 320px at 1.5 is left out: a long word in a three-column table cannot fit there.
SETTINGS = ((360, 1.3), (320, 1.3), (360, 1.5))
# Gmail drops <details>, so every card shows open and the expand hints stay hidden: the probe lays the page out so.
PROBE = r"""<script>(function(){
const W=%d,Z=%s;document.body.style.width=W+'px';document.body.style.margin='0';
document.querySelectorAll('details').forEach(d=>d.open=true);
document.querySelectorAll('.mk-hint').forEach(h=>h.style.setProperty('display','none','important'));
const els=[...document.querySelectorAll('body *')];
const sizes=els.map(e=>parseFloat(getComputedStyle(e).fontSize));
els.forEach((e,i)=>{if(sizes[i]>0)e.style.setProperty('font-size',(sizes[i]*Z)+'px','important');});
const right=Math.max(...els.map(e=>e.getBoundingClientRect().right));
function minWidth(e){const p=document.createElement('div');p.style.cssText='position:absolute;left:0;top:0;width:min-content;visibility:hidden';
 p.appendChild(e.cloneNode(true));document.body.appendChild(p);const w=p.getBoundingClientRect().width;p.remove();return w;}
function inset(e){const s=getComputedStyle(e);return ['paddingLeft','paddingRight','borderLeftWidth','borderRightWidth'].reduce((a,k)=>a+(parseFloat(s[k])||0),0);}
const wide=[];
function walk(e,room){const inner=room-inset(e);
 const kids=[...e.children].filter(c=>getComputedStyle(c).display!=='none'&&minWidth(c)>inner+1);
 if(!kids.length){wide.push([Math.round(minWidth(e)),Math.round(room),e.tagName,e.textContent.trim().slice(0,70)]);return;}
 kids.slice(0,3).forEach(c=>walk(c,inner));}
const outer=document.querySelector('body>table table');
(outer?[...outer.rows].map(r=>r.cells[0]).filter(Boolean):[document.body]).forEach(b=>{if(minWidth(b)>W-7)walk(b,W-8);});
console.log('PHONEFIT '+encodeURIComponent(JSON.stringify({content:Math.round(right),wide:wide.slice(0,6)})));
})();</script>"""


def measure(html: str, width: int, scale: float, work: Path) -> dict:
    """Lay `html` out at `width` with every font scaled by `scale`; read the result from Chrome's console log."""
    # A profile per run: Chrome's helper processes can still hold the last one's log for a moment.
    run = Path(tempfile.mkdtemp(dir=work))
    page = run / "page.html"
    page.write_text(html.replace("</body>", PROBE % (width, scale) + "</body>"), encoding="utf-8")
    log = run / "profile" / "chrome_debug.log"
    # The page URL must use the long path: a file URL built from an 8.3 short name (MICHAE~1) loads nothing.
    subprocess.run([str(CHROME), "--headless=new", "--disable-gpu", "--no-first-run", "--enable-logging", "--log-level=0",
                    f"--user-data-dir={run / 'profile'}", "--window-size=600,1600", f"--screenshot={run / 'shot.png'}",
                    page.as_uri()], capture_output=True, timeout=60, check=False)
    for _ in range(20):   # The renderer's console line can land after the browser process has exited.
        found = log.exists() and re.search(r'"PHONEFIT (\S+)", source', log.read_text(encoding="utf-8", errors="replace"))
        if found:
            return json.loads(unquote(found.group(1)))
        time.sleep(0.5)
    raise RuntimeError("Chrome did not report a measurement")


def main(paths: list[str]) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    if not CHROME.exists():
        print(f"Chrome not found at {CHROME}")
        return 2
    over = False
    work = Path(tempfile.mkdtemp(prefix="phone-fit-")).resolve()
    try:
        for path in paths:
            html = Path(path).read_text(encoding="utf-8")
            for width, scale in SETTINGS:
                result = measure(html, width, scale, work)
                fits = result["content"] <= width
                over |= not fits
                print(f"{Path(path).name} {width}px x{scale}: {'fits' if fits else 'WIDER'} ({result['content']}px)")
                for needed, room, tag, text in result["wide"] if not fits else []:
                    print(f"    needs {needed}px of {room}px: <{tag.lower()}> {text}")
    finally:
        for _ in range(10):   # Chrome's helper processes can hold the profile for a moment (dev-notes TS-045).
            shutil.rmtree(work, ignore_errors=True)
            if not work.exists():
                break
            time.sleep(0.5)
        if work.exists():
            print(f"Could not remove the Chrome profile at {work}; delete it by hand.")
    return 1 if over else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]) if len(sys.argv) > 1 else print(__doc__) or 2)
