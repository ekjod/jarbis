from __future__ import annotations
import html
import re
from typing import Dict
CSS = "\n@page { size: A4; margin: 0; }\n* { box-sizing: border-box; margin: 0; padding: 0; }\nhtml, body { width: 210mm; }\nbody { font-family: Arial, 'Liberation Sans', Helvetica, sans-serif; color: #1f1f1f; font-size: 9.3pt; line-height: 1.26; }\n.page { width: 210mm; padding: 9mm 12.5mm 6mm; }\nh1 { font-size: 19pt; letter-spacing: .2px; color: #111; }\n.contact { font-size: 8.8pt; color: #444; margin-top: .6mm; }\n.contact a { color: #1a4fa0; text-decoration: none; }\n.head { font-size: 10.2pt; font-weight: 700; color: #1a4fa0; margin-top: 1.6mm; }\n.sum { margin-top: 1mm; }\nh2 { font-size: 9.6pt; text-transform: uppercase; letter-spacing: .6px; color: #1a4fa0; border-bottom: 1px solid #c9d3e3;\n     padding-bottom: .5mm; margin: 2.6mm 0 1.2mm; }\n.it { margin-bottom: 1.4mm; }\n.row { display: flex; justify-content: space-between; align-items: baseline; gap: 4mm; }\n.row b { font-size: 9.8pt; }\n.row span { color: #555; font-size: 8.9pt; white-space: nowrap; }\n.org { color: #333; }\n.desc { color: #666; font-style: italic; font-size: 8.9pt; }\nul { margin: .3mm 0 0 4mm; }\nli { margin-bottom: .3mm; }\n.kv p { margin-bottom: .4mm; }\n.kv b { color: #222; }\n.edu p { margin-bottom: .5mm; }\n"

def md(t) -> str:
    t = html.escape(str(t or ''))
    return re.sub('\\*\\*(.+?)\\*\\*', '<b>\\1</b>', t)

def _contact(c: str) -> str:
    m = re.match('^(LinkedIn|Portfolio|GitHub|Website):\\s*(https?://\\S+)$', c.strip(), re.I)
    if m:
        return f'<a href="{html.escape(m.group(2))}">{html.escape(m.group(1))}</a>'
    return md(c)

def page(v: Dict) -> str:
    side = v.get('side') or {}
    out = [f'<div class="page"><h1>{md(v.get('name') or '')}</h1>', '<div class="contact">' + ' · '.join((_contact(c) for c in v.get('contact') or [])) + '</div>', f'<div class="head">{md(v.get('headline'))}</div>', f'<div class="sum">{md(v.get('summary'))}</div>']
    for sec in v.get('sections') or []:
        out.append(f'<h2>{md(sec['title'])}</h2>')
        for it in sec['items']:
            right = f'<span>{md(it.get('dates'))}</span>' if it.get('dates') else ''
            out.append(f'<div class="it"><div class="row"><b>{md(it['title'])}</b>{right}</div>')
            if it.get('org'):
                out.append(f'<div class="org">{md(it['org'])}</div>')
            if it.get('desc'):
                out.append(f'<div class="desc">{md(it['desc'])}</div>')
            out.append('<ul>' + ''.join((f'<li>{md(b)}</li>' for b in it.get('bullets') or [])) + '</ul></div>')
    if v.get('education'):
        out.append('<h2>Education</h2><div class="edu">')
        for i, e in enumerate(v['education']):
            cw = side.get('mba_coursework') if i == 0 and side.get('mba_coursework') else e.get('coursework')
            out.append(f'<div class="row"><span style="color:#1f1f1f;font-size:9.3pt;white-space:normal"><b>{md(e['title'])}</b> · {md(e.get('org'))}</span><span>{md(e.get('dates'))}</span></div>' + (f'<p class="desc">Coursework: {md(cw)}</p>' if cw else ''))
        out.append('</div>')
    if side.get('skills'):
        out.append('<h2>Skills</h2><div class="kv">' + ''.join((f'<p><b>{md(t)}:</b> {md(x)}</p>' for t, x in side['skills'])) + '</div>')
    if side.get('certs'):
        out.append('<h2>Certifications</h2><p>' + ' · '.join((md(c) for c in side['certs'])) + '</p>')
    if v.get('languages'):
        out.append('<h2>Languages</h2><p>' + md(' · '.join(v['languages'])) + '</p>')
    out.append('</div>')
    title = html.escape(f'{v.get('name') or 'CV'} – CV')
    return f'<!doctype html><html><head><meta charset="utf-8"><title>{title}</title><style>{CSS}</style></head><body>{''.join(out)}</body></html>'
