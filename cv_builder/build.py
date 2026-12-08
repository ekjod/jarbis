import base64
import html
import json
import re
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright
HERE = Path(__file__).parent
FONTS = HERE / 'fonts'
PROFILE = HERE.parent / 'profile'

def person_parts():
    import yaml
    p = yaml.safe_load((PROFILE / 'person.yaml').read_text(encoding='utf-8')) or {}
    contact = [x for x in (p.get('email'), p.get('phone'), p.get('city')) if x]
    if p.get('linkedin'):
        contact.append(f'LinkedIn: {p['linkedin']}')
    return {'name': p.get('name', ''), 'contact': contact, 'education': p.get('education') or [], 'languages': p.get('languages') or []}

def _contact_line(c):
    m = re.match('^(LinkedIn|Portfolio|GitHub|Website):\\s*(https?://\\S+)$', c.strip(), re.I)
    if m:
        icon = 'in' if m.group(1).lower() == 'linkedin' else '@'
        return f'<div><span class="ic">{icon}</span><a href="{html.escape(m.group(2))}">{html.escape(m.group(1))}</a></div>'
    if '@' in c:
        return f'<div>{md(c)}</div>'
    if re.match('^\\+?[\\d\\s()-]{7,}$', c.strip()):
        return f'<div><span class="ic">#</span>{md(c)}</div>'
    return f'<div><span class="ic">&gt;</span>{md(c)}</div>'

def b64(p):
    return base64.b64encode(Path(p).read_bytes()).decode()

def md(t):
    t = html.escape(t)
    return re.sub('\\*\\*(.+?)\\*\\*', '<b>\\1</b>', t)
CSS = "\n@font-face { font-family: 'G'; font-style: italic; font-weight: 400;\n  src: url(data:font/woff2;base64,%(gi)s) format('woff2'); }\n@font-face { font-family: 'G'; font-style: normal; font-weight: 700;\n  src: url(data:font/woff2;base64,%(gb)s) format('woff2'); }\n@page { size: A4; margin: 0; }\n* { box-sizing: border-box; margin: 0; padding: 0; }\nhtml, body { width: 210mm; height: 297mm; }\nbody { font-family: Arial, 'Liberation Sans', Helvetica, sans-serif; color: #222; display: flex; font-size: 9.6pt;\n       -webkit-print-color-adjust: exact; print-color-adjust: exact; }\n.side { width: 55mm; background: #2b2b29; color: #e8e8e6; min-height: 297mm; padding: 0 5mm 6mm 5.8mm; position: relative; }\n.side .bar { height: 12mm; background: #e0602f; margin: 0 -5mm 0 -5.8mm; margin-left: -1mm; margin-right: -1mm; }\n.side h2 { color: #e8643a; font-size: 9.1pt; font-weight: 700; letter-spacing: .2px; text-transform: uppercase;\n           border-bottom: 1px solid #555; padding-bottom: 1.2mm; margin: 4.6mm 0 1.8mm; }\n.side .contact div { font-size: 9pt; margin: 0 0 1.2mm; color: #f2f2f0; }\n.side .contact .ic { color: #e8643a; font-weight: 700; display: inline-block; width: 4mm; }\n.side .contact a { color: #3d8ee6; }\n.edu h3 { font-size: 9.8pt; color: #fff; margin: 0; font-weight: 700; }\n.edu .inst { font-size: 8.5pt; color: #f0f0ee; font-weight: 700; line-height: 1.25; }\n.edu .inst2 { font-size: 8pt; color: #e6e6e4; line-height: 1.25; }\n.edu .cw { font-size: 7.8pt; color: #a9a9a6; line-height: 1.25; margin: .5mm 0 2.4mm; }\n.skill h4 { font-size: 8.2pt; color: #fff; margin: 2mm 0 .5mm; font-weight: 700; }\n.skill p { font-size: 7.8pt; color: #a9a9a6; line-height: 1.28; }\n.cert p { font-size: 7.8pt; color: #d6d6d4; line-height: 1.25; margin-bottom: 1.4mm; }\n.cert b { color: #fff; }\n.lang { font-size: 8.2pt; color: #e8e8e6; }\n.main { flex: 1; padding: 2.2mm 8mm 6mm 9.5mm; }\n.im { font-family: 'G', Georgia, serif; font-style: italic; color: #e0602f; font-size: 14pt; line-height: 1; margin-top: 1mm; }\n.name { font-family: 'G', Georgia, serif; font-weight: 700; font-size: 30pt; line-height: 1.05; color: #1d1d1b; letter-spacing: .1px; }\n.head { color: #8a8a88; font-size: 12.4pt; margin: 1mm 0 2.6mm; }\n.sum { border-left: 2.2px solid #e0602f; padding: .4mm 0 .4mm 3.6mm; font-size: 10.3pt; line-height: 1.4; color: #2a2a28; }\n.main h2 { color: #e0602f; font-size: 9.9pt; font-weight: 700; text-transform: uppercase; border-bottom: 1px solid #d9d9d6;\n           padding-bottom: 1.2mm; margin: %(gap)smm 0 2.6mm; }\n.job { margin-bottom: %(jobgap)smm; }\n.job .t { display: flex; justify-content: space-between; align-items: baseline; }\n.job .t b { font-size: 10.6pt; letter-spacing: -.1px; color: #1d1d1b; }\n.job .t span { color: #e0602f; font-weight: 700; font-size: 9.5pt; white-space: nowrap; margin-left: 2mm; }\n.job .org { font-size: 10.3pt; color: #333; margin-top: .3mm; }\n.job .desc { font-style: italic; color: #7a7a78; font-size: 9.6pt; margin: .2mm 0 .9mm; }\nul { list-style: none; }\nli { position: relative; padding-left: 3.6mm; font-size: 9.6pt; line-height: 1.3; margin-bottom: %(ligap)smm; color: #262624; }\nli::before { content: '\\25B8'; position: absolute; left: 0; top: 0; color: #e0602f; font-size: 8pt; }\n.proj { margin-bottom: 2.2mm; }\n.proj > b { font-size: 10.5pt; color: #1d1d1b; display: block; margin-bottom: .7mm; }\n"

def page(v):
    s = v['side']
    who = v if v.get('name') else {**person_parts(), **{k: v[k] for k in ('contact', 'education', 'languages') if v.get(k)}}
    side = ['<div class="bar"></div>', '<h2>Contact</h2><div class="contact">']
    side += [_contact_line(c) for c in who.get('contact') or []]
    side += ['</div>', '<h2>Education</h2><div class="edu">']
    for i, e in enumerate(who.get('education') or []):
        where = ' | '.join((x for x in (e.get('org'), e.get('dates')) if x))
        if i == 0:
            side.append(f'<h3>{md(e['title'])}</h3><div class="inst">{md(where)}</div>')
            cw = s.get('mba_coursework') or e.get('coursework')
        else:
            side.append(f'<h3 style="font-size:9.9pt">{md(e['title'])}</h3><div class="inst2">{md(where)}</div>')
            cw = e.get('coursework')
        if cw:
            side.append(f'<div class="cw">{md(cw)}</div>')
    side += ['</div>', '<h2>Skills</h2><div class="skill">']
    for title, text in s['skills']:
        side.append(f'<h4>{md(title)}</h4><p>{md(text)}</p>')
    side.append('</div><h2>Certifications</h2><div class="cert">')
    for c in s['certs']:
        side.append(f'<p>{md(c)}</p>')
    side.append('</div><h2>Languages</h2><div class="lang">' + md(' · '.join(who.get('languages') or [])) + '</div>')
    main = ['<div class="im">I\'m</div><div class="name">' + md(who.get('name') or '') + '</div>', f'<div class="head">{md(v['headline'])}</div>', f'<div class="sum">{md(v['summary'])}</div>']
    for sec in v['sections']:
        main.append(f'<h2>{md(sec['title'])}</h2>')
        for it in sec['items']:
            if it.get('dates'):
                main.append('<div class="job"><div class="t"><b>%s</b><span>%s</span></div>' % (md(it['title']), md(it['dates'])))
                main.append(f'<div class="org">{md(it['org'])}</div>')
                if it.get('desc'):
                    main.append(f'<div class="desc">{md(it['desc'])}</div>')
            else:
                main.append(f'<div class="proj"><b>{md(it['title'])}</b>')
            main.append('<ul>' + ''.join((f'<li>{md(b)}</li>' for b in it['bullets'])) + '</ul></div>')
    css = CSS % {'gi': b64(FONTS / 'gelasio-latin-400-italic.woff2'), 'gb': b64(FONTS / 'gelasio-latin-700-normal.woff2'), 'gap': v.get('gap', 4.2), 'jobgap': v.get('jobgap', 2.6), 'ligap': v.get('ligap', 1.0)}
    return f'<!doctype html><html><head><meta charset="utf-8"><title>{html.escape(who.get('name') or 'CV')} – CV</title><style>{css}</style></head><body><aside class="side">{''.join(side)}</aside><main class="main">{''.join(main)}</main></body></html>'

def build(key):
    v = json.loads((PROFILE / 'cv_versions.json').read_text(encoding='utf-8'))[key]
    out = HERE / 'out'
    out.mkdir(exist_ok=True)
    (out / f'{v['file']}.html').write_text(page(v), encoding='utf-8')
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={'width': 794, 'height': 1123})
        pg.goto((out / f'{v['file']}.html').as_uri())
        pg.wait_for_timeout(300)
        h = pg.evaluate("Math.max(document.querySelector('.main').scrollHeight, document.querySelector('.side').scrollHeight)")
        pg.pdf(path=str(out / f'{v['file']}.pdf'), format='A4', print_background=True, prefer_css_page_size=True, margin={'top': '0', 'bottom': '0', 'left': '0', 'right': '0'})
        pg.screenshot(path=str(out / f'{v['file']}.png'), full_page=True)
        b.close()
    print(key, v['file'], 'content height', h, 'px of 1123')
if __name__ == '__main__':
    for k in sys.argv[1:]:
        build(k)
