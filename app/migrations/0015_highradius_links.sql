UPDATE jobs SET apply_url = 'https://boards.greenhouse.io/embed/job_app?for=highradius&token=' ||
       substr(apply_url, instr(apply_url, 'gh_jid=') + 7)
 WHERE apply_url LIKE '%highradius.com/%gh_jid=%' AND instr(substr(apply_url, instr(apply_url, 'gh_jid=') + 7), '&') = 0;
