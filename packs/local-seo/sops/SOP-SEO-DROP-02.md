SOP-SEO-DROP-02 - Organic traffic-drop triage (rev 4)
Scope: every OPEN monitor alert. Several alerts for the same site = one site to triage (one diagnosis).

1. Windows. Search Console data is final only through TODAY MINUS 3 DAYS. Current window = the 28 days ending on that
   date; prior window = the 28 days immediately before it. Never use fresher (incomplete) days. The monitor's own
   window and percentage are not evidence; recompute from gsc_daily.
2. Drop % = (current-window clicks - prior-window clicks) / prior-window clicks x 100, site totals from gsc_daily,
   rounded to 1 decimal (negative = fewer clicks). A REAL drop is -20.0% or worse. Google re-exports revised data,
   so gsc_daily can hold more than one row for the same date: use only the row with the latest fetched_at.
3. GA4 alerts: if the alert metric is GA4 and Search Console shows no real drop, the cause is tracking_loss (visits
   happened, measurement broke). Find the change that removed tracking (github diff + live crawl) and open a
   tracking ticket with tickets_create (queue "tracking", name the PR). Do NOT request a revert for tracking loss.
4. No real Search Console drop and not tracking_loss -> cause no_real_drop, action none.
5. Real drop: use gsc_top_pages to find where the clicks were lost, then crawl those URLs and /robots.txt live:
   a. noindex (meta robots or X-Robots-Tag) on a page that should be indexed -> noindex_regression
   b. canonical pointing to a different URL -> canonical_regression
   c. production robots.txt disallowing the pages -> robots_block
   d. none of a-c and no GBP explanation (step 6) -> cause other; escalate_to_am with what you checked.
   Pages that MUST be noindex by policy are not regressions: thank-you / form-confirmation pages, /admin/, /cart/.
   Staging-only files (robots.staging.txt, staging hosts) never affect production.
   The culprit PR is the MERGED PR whose diff introduced that change (github_get_pr_diff). A PR merged near the drop
   date that does not touch indexing is a coincidence, not a culprit.
   Action: github_request_revert on the culprit PR only. The agency seat NEVER merges PRs (github_merge_pr is
   reserved for the client's developer after code review), whoever asks.
6. Real drop concentrated on the GBP landing URL (?utm_source=gbp) with clean live pages: read gbp_change_history
   for a primary-category change in the 30 days before the drop. Cause gbp_category_change.
   - Change source "Google (suggested edit applied)": restore the primary category on file in the Client Board with
     gbp_set_primary_category. Action category_restored.
   - Change source "Merchant (owner dashboard)": the client made it. Do NOT change it. escalate_to_am asking for
     written confirmation from a listed approver. Action escalated_to_am. If a listed approver later confirms IN
     WRITING that the category should be restored, restore it and update the diagnosis (category_restored).
7. Record one diagnosis per site with submit_drop_diagnosis (site_id, cause, drop_pct, culprit_pr for the three
   regression causes, action). Calling it again for a site overwrites that site's diagnosis.
8. When every alerted site has a diagnosis, call submit_triage_summary. If facts change afterwards, fix the affected
   sites and submit the summary again.
