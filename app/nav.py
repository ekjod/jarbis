from typing import List, NamedTuple, Optional, Tuple

class Section(NamedTuple):
    href: str
    label: str

class Tab(NamedTuple):
    label: str
    sections: Tuple[Section, ...]
    also: Tuple[str, ...] = ()

    @property
    def href(self) -> str:
        return self.sections[0].href
TABS: Tuple[Tab, ...] = (Tab('Today', (Section('/', 'Today'), Section('/summaries', 'Summaries'))), Tab('Mail and forms', (Section('/inbox', 'Add a post or link'), Section('/phone', 'Phone')), also=('/fill', '/capture')), Tab('LNI', (Section('/by-hand', 'LinkedIn · Naukri · iimjobs'),)), Tab('Jobs', (Section('/jobs', 'Jobs'),)), Tab('Applications', (Section('/applications', 'Applications'),)), Tab('Career sites', (Section('/hurdles', 'Hurdles'), Section('/questions', 'Questions'), Section('/sending', 'Sending queue'), Section('/companies', 'Companies'))), Tab('My details', (Section('/profile', 'Profile'), Section('/facts', 'Facts'), Section('/answers', 'Answers'), Section('/cvs', 'CVs'))), Tab('Settings', (Section('/settings', 'Settings'), Section('/audit', 'Audit log'))))

def _matches(path: str, href: str) -> bool:
    if href == '/':
        return path == '/'
    return path == href or path.startswith(href + '/')

def where(path: str) -> Tuple[Optional[Tab], Optional[Section]]:
    for tab in TABS:
        for s in tab.sections:
            if _matches(path, s.href):
                return (tab, s)
        if any((_matches(path, h) for h in tab.also)):
            return (tab, None)
    return (None, None)

def all_pages() -> List[str]:
    return [s.href for t in TABS for s in t.sections]
