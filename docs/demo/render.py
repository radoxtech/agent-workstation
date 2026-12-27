"""Turn session.json into the README pictures in docs/media.

    python3 docs/demo/render.py            # the animated SVGs
    python3 docs/demo/render.py --png      # also PNG stills, needs Google Chrome or Chromium
"""
import json
import os
import shutil
import subprocess
import sys
import textwrap
from html import escape
from pathlib import Path

HERE = Path(__file__).resolve().parent
MEDIA = HERE.parent / "media"
SESSION = json.loads((HERE / "session.json").read_text())
STEPS = SESSION["steps"]
BG, PANEL, LINE, TEXT, DIM = "#0B1020", "#121A30", "#26324F", "#E6EBF5", "#8593B2"
TEAL, VIOLET, AMBER, RED, GREEN = "#2DD4BF", "#A78BFA", "#FBBF24", "#F87171", "#4ADE80"
MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,'DejaVu Sans Mono',monospace"
SANS = "-apple-system,'Segoe UI',Helvetica,Arial,sans-serif"
WIDTH, COLS, ROW = 860, 86, 23


def message(step):
    """(status, the sentence the proxy answered with)"""
    status, body = STEPS[step]
    data = json.loads(body)
    if "choices" in data:
        return status, data["choices"][0]["message"]["content"]
    if "error" in data:
        return status, data["error"]["message"]
    return status, data.get("description") or data["message"]


def scene(comment, command, step):
    status, text = message(step)
    rows = [("comment", "# " + comment), ("cmd", "$ " + command)]
    color = "ok" if status < 300 else "no"
    for i, part in enumerate(textwrap.wrap(f"{status}  {text}", COLS - 2, subsequent_indent="     ")):
        rows.append((color, part))
    return rows


def terminal(title, scenes, animate=False):
    """An SVG terminal window; with animate the scenes appear one after another and loop."""
    rows = [r for i, s in enumerate(scenes) for r in ([("gap", "")] if i else []) + s]
    height = 62 + ROW * len(rows) + 14
    colors = {"comment": DIM, "cmd": TEXT, "ok": GREEN, "no": RED, "gap": TEXT}
    total = 4 * len(scenes) + 4
    css, body, y, index = [], [], 78, 0
    for n, s in enumerate(scenes):
        if n:
            y += ROW
        for k, (kind, text) in enumerate(s):
            cls = ""
            if animate:
                start = 100 * (4 * n + (0.3 if k == 0 else 0.9 if k == 1 else 2.2)) / total
                css.append(f"@keyframes r{index}{{0%,{start:.2f}%{{opacity:0}}{start + 0.8:.2f}%,97%{{opacity:1}}100%{{opacity:0}}}}"
                           f".r{index}{{animation:r{index} {total}s infinite}}")
                cls = f' class="r{index}"'
            body.append(f'<text{cls} x="24" y="{y}" fill="{colors[kind]}" xml:space="preserve">{escape(text)}</text>')
            y += ROW
            index += 1
    still = "@media (prefers-reduced-motion:reduce){text{animation:none!important;opacity:1!important}}" if animate else ""
    dots = "".join(f'<circle cx="{26 + 20 * i}" cy="24" r="6" fill="{c}"/>' for i, c in enumerate([RED, AMBER, GREEN]))
    alt = escape(" ".join(t for _, t in rows if t))
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {height}" width="{WIDTH}" height="{height}" role="img">'
            f"<title>{escape(title)}</title><desc>{alt}</desc><style>{''.join(css)}{still}</style>"
            f'<rect x=".5" y=".5" width="{WIDTH - 1}" height="{height - 1}" rx="12" fill="{BG}" stroke="{LINE}"/>'
            f'<path d="M.5 48V12.5a12 12 0 0 1 12-12h{WIDTH - 25}a12 12 0 0 1 12 12V48z" fill="{PANEL}"/>{dots}'
            f'<text x="{WIDTH / 2}" y="29" text-anchor="middle" fill="{DIM}" font-family="{SANS}" font-size="13">{escape(title)}</text>'
            f'<g font-family="{MONO}" font-size="14.5">{"".join(body)}</g></svg>\n')


def flow():
    """The idea in one loop: a local token goes in, the real key goes out; a bad request stops at the proxy."""
    def box(x, w, title, sub, color):
        return (f'<rect x="{x}" y="70" width="{w}" height="120" rx="14" fill="{PANEL}" stroke="{color}" stroke-width="1.5"/>'
                f'<text x="{x + w / 2}" y="125" text-anchor="middle" fill="{TEXT}" font-size="19" font-weight="600">{title}</text>'
                f'<text x="{x + w / 2}" y="150" text-anchor="middle" fill="{DIM}" font-size="13">{sub}</text>')

    def pill(cls, text, color, w, y):
        return (f'<g class="{cls}"><rect x="{-w / 2}" y="{y - 15}" width="{w}" height="30" rx="15" fill="{BG}" stroke="{color}" stroke-width="1.5"/>'
                f'<text y="{y + 5}" text-anchor="middle" fill="{color}" font-size="13" font-family="{MONO}">{text}</text></g>')

    css = """
.a,.b,.c,.no{animation:9s infinite both}
.a{animation-name:a}.b{animation-name:b}.c{animation-name:c}.no{animation-name:n}
@keyframes a{0%{transform:translateX(265px);opacity:0}4%{opacity:1}16%{transform:translateX(330px);opacity:1}20%,100%{transform:translateX(345px);opacity:0}}
@keyframes b{0%,20%{transform:translateX(575px);opacity:0}24%{opacity:1}38%{transform:translateX(640px);opacity:1}44%,100%{transform:translateX(655px);opacity:0}}
@keyframes c{0%,52%{transform:translateX(265px);opacity:0}56%{opacity:1}68%{transform:translateX(330px);opacity:1}72%,100%{transform:translateX(345px);opacity:0}}
@keyframes n{0%,71%{opacity:0}74%,96%{opacity:1}100%{opacity:0}}
@media (prefers-reduced-motion:reduce){.a,.b,.c,.no{animation:none}.a{transform:translateX(300px)}.b{transform:translateX(610px)}.c,.no{opacity:0}}
"""
    arrow = lambda x1, x2: f'<path d="M{x1} 130H{x2}m-8-6 8 6-8 6" fill="none" stroke="{LINE}" stroke-width="2"/>'
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 900 260" width="900" height="260" role="img" font-family="{SANS}">'
            "<title>How it works</title><desc>The agent sends a local token. The proxy checks the request and adds the real key. "
            f"A request that is not allowed stops at the proxy.</desc><style>{css}</style>"
            f'<rect x=".5" y=".5" width="899" height="259" rx="14" fill="{BG}" stroke="{LINE}"/>'
            + arrow(210, 372) + arrow(530, 692)
            + box(40, 168, "AI agent", "no real credentials", VIOLET) + box(374, 154, "proxy", "checks, then adds key", TEAL)
            + box(694, 166, "service", "LLM, git, Telegram", AMBER)
            + pill("a", "local token", DIM, 104, 100) + pill("b", "real key", AMBER, 88, 100) + pill("c", "merge main", DIM, 104, 100)
            + f'<g class="no"><rect x="381" y="205" width="140" height="32" rx="16" fill="{BG}" stroke="{RED}" stroke-width="1.5"/>'
              f'<text x="451" y="226" text-anchor="middle" fill="{RED}" font-size="14" font-family="{MONO}">403 refused</text></g></svg>\n')


def chrome():
    for c in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "google-chrome", "chromium"):
        if os.path.exists(c) or shutil.which(c):
            return c
    sys.exit("Chrome not found")


def main():
    MEDIA.mkdir(exist_ok=True)
    llm_ok = scene("Call an allowed model on OpenRouter. The agent only knows its local token.", "ask z-ai/glm-5.3-flash \"Hi\"", "llm_ok")
    llm_no = scene("The agent would rather have Opus 5.6. You did not allow it.", "ask anthropic/claude-opus-5.6 \"Hi\"", "llm_model")
    llm_bad = scene("Try a token the proxy does not know.", "ask z-ai/glm-5.3-flash \"Hi\" --token stolen", "llm_token")
    merge = scene("Merge its own pull request.", "PUT /repos/acme/webapp/pulls/7/merge", "git_merge")
    repo = scene("Read a repository that is not on the list.", "GET /repos/acme/payroll/pulls", "git_repo")
    secrets = scene("List the CI secrets.", "GET /repos/acme/webapp/actions/secrets", "git_secrets")
    chat = scene("Write to somebody else's chat.", "sendMessage chat_id=999 text=\"Hi\"", "tg_chat")
    hook = scene("Redirect the bot to another server.", "setWebhook url=https://example.com", "tg_method")
    (MEDIA / "how-it-works.svg").write_text(flow())
    (MEDIA / "demo.svg").write_text(terminal("my-agent", [llm_ok, llm_no, merge, chat], animate=True))
    stills = {"llm-proxy": [llm_ok, llm_no, llm_bad], "git-proxy": [merge, repo, secrets], "telegram-proxy": [chat, hook]}
    for name, scenes in stills.items():
        svg = terminal(name, scenes)
        if "--png" not in sys.argv:
            continue
        height = int(svg.split('height="', 1)[1].split('"', 1)[0])
        page = MEDIA / f".{name}.html"
        page.write_text(f"<!doctype html><meta charset=utf-8><style>body{{margin:0;background:transparent}}svg{{display:block}}</style>{svg}")
        subprocess.run([chrome(), "--headless", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=2",
                        "--default-background-color=00000000", f"--window-size={WIDTH},{height}",
                        f"--screenshot={MEDIA / (name + '.png')}", page.as_uri()], check=True, capture_output=True, timeout=60)
        page.unlink()


if __name__ == "__main__":
    main()
