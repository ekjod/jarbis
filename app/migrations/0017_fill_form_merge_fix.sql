UPDATE jobs SET apply_url = (SELECT a.form_url FROM applications a WHERE a.job_id = jobs.id AND a.state = 'submitted'
                             AND a.form_url IS NOT NULL ORDER BY a.id DESC LIMIT 1)
WHERE dedupe_key = 'unknown company|application form|'
  AND EXISTS (SELECT 1 FROM applications a WHERE a.job_id = jobs.id AND a.state = 'submitted'
              AND a.form_url IS NOT NULL AND a.form_url != jobs.apply_url);
