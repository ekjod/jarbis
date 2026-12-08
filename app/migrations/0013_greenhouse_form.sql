UPDATE jobs SET apply_url = 'https://boards.greenhouse.io/embed/job_app?for=' ||
       (SELECT c.board FROM companies c WHERE c.id = jobs.company_id) || '&token=' || jobs.platform_job_id
 WHERE platform = 'greenhouse' AND platform_job_id IS NOT NULL AND platform_job_id != ''
   AND (SELECT c.board FROM companies c WHERE c.id = jobs.company_id AND c.ats = 'greenhouse') IS NOT NULL;
