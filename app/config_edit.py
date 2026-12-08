from __future__ import annotations
import re
from pathlib import Path
from typing import List

class ConfigEditError(Exception):
    pass

def _scalar(value: str) -> str:
    v = str(value)
    if re.fullmatch('[A-Za-z0-9._@+:/-]+', v) and (not v.lower() in ('yes', 'no', 'true', 'false', 'null', 'on', 'off')):
        return v
    return '"' + v.replace('\\', '\\\\').replace('"', '\\"') + '"'

def set_value(path: Path, dotted: str, value: str) -> None:
    lines: List[str] = Path(path).read_text(encoding='utf-8').splitlines(keepends=True)
    parts = dotted.split('.')
    i, indent = (0, -1)
    for depth, part in enumerate(parts):
        if part.isdigit():
            want, seen = (int(part), -1)
            while i < len(lines):
                m = re.match('^(\\s*)- ', lines[i])
                cur = len(re.match('^(\\s*)', lines[i]).group(1))
                if lines[i].strip() and (not lines[i].lstrip().startswith('#')) and (cur <= indent) and (not m):
                    raise ConfigEditError(f'{dotted}: no item {want}')
                if m and len(m.group(1)) >= indent:
                    seen += 1
                    if seen == want:
                        indent = len(m.group(1))
                        break
                i += 1
            else:
                raise ConfigEditError(f'{dotted}: no item {want}')
            continue
        last = depth == len(parts) - 1
        rx = re.compile('^(\\s*(?:- )?)' + re.escape(part) + ':(\\s*)(.*?)(\\s+#.*)?$')
        start = i
        while i < len(lines):
            line = lines[i].rstrip('\n')
            m = rx.match(line)
            cur = len(re.match('^(\\s*)', line).group(1))
            if m and (len(m.group(1)) > indent or (m.group(1).endswith('- ') and len(m.group(1)) - 2 >= indent)):
                if last:
                    comment = m.group(4) or ''
                    lines[i] = f'{m.group(1)}{part}: {_scalar(value)}{comment}\n'
                    Path(path).write_text(''.join(lines), encoding='utf-8')
                    return
                indent = len(m.group(1))
                i += 1
                break
            if line.strip() and (not line.lstrip().startswith('#')) and (cur <= indent) and (depth > 0) and (i != start):
                raise ConfigEditError(f"{dotted}: '{part}' isn't in config.yaml")
            i += 1
        else:
            raise ConfigEditError(f"{dotted}: '{part}' isn't in config.yaml")
    raise ConfigEditError(f'{dotted}: not a value')
