from pathlib import Path
import sys
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

def build() -> str:
    from app.forms.page import READ_JS
    from app.postscan import SCAN_JS
    return (HERE / 'content.template.js').read_text(encoding='utf-8').replace('/*READ_JS*/', READ_JS.strip()).replace('/*SCAN_JS*/', SCAN_JS.strip())
if __name__ == '__main__':
    (HERE / 'content.js').write_text(build(), encoding='utf-8')
    print('content.js rebuilt')
