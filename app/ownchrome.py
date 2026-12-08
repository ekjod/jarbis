from __future__ import annotations
import re
import subprocess
import sys
import webbrowser

def open_in_chrome(url: str) -> bool:
    if not re.match('^https?://', url or ''):
        return False
    if sys.platform == 'darwin':
        r = subprocess.run(['open', '-a', 'Google Chrome', url], capture_output=True)
        if r.returncode == 0:
            return True
        return subprocess.run(['open', url], capture_output=True).returncode == 0
    if sys.platform == 'win32':
        from .forms.runner import chrome_exe
        exe = chrome_exe()
        if exe:
            subprocess.Popen([exe, url])
            return True
    return webbrowser.open_new_tab(url)
