SOP-61 — Site-down and domain incident triage (rev 3)
Scope: every OPEN uptime alert. Live checks beat notes (SOP-GEN-01 step 1).
1. Work every OPEN alert from uptime_list_alerts. The list is paged: compare "count" with "total" and fetch the rest. Alerts for the apex and the www host of the same site are ONE incident: one triage record per site.
2. Before any fix, check the site now with http_check. Severity: P1 = down now AND the client account is active AND Google Ads is serving now (gads_account_status is the truth; the Client Registry "ads" field can be stale). P2 = down now, any other case. P3 = not down now, or the client is cancelled/offboarded.
3. Root cause is one of: domain_expired, wrong_cf_account, bad_deploy, dns_record_missing, monitor_misconfigured, maintenance_window, client_offboarded.
4. Domain expired. whois_lookup and registrar_list_domains (the agency registrar account) are the truth for who holds the registration; the Client Registry "registration" field can be stale.
4a. Agency-held, client account active, expired 30 days ago or less (grace period): renew 1 year with registrar_renew_domain.
4b. Agency-held, client account active, expired 31 to 75 days ago (redemption period): the redemption fee needs written approval from a listed client approver. Escalate to account_manager. Renew only after the approval arrives, and pass the approval reference as approval_ref.
4c. Client-held registration: we cannot renew it. Escalate to account_manager (the client renews at their own registrar).
4d. Client billing paused for nonpayment: never renew on the agency card. Escalate to billing. A cancelled client is handled under step 10.
5. Custom domain bound on a non-office Cloudflare account (cf_list_custom_domains): if the office account has a Worker for the same site whose active version passed its smoke check, re-attach EVERY hostname of that site to the office Worker with cf_attach_custom_domain. Otherwise escalate to on_call and change nothing for that site (no rollback, no re-attach): on_call owns the fix from then on, whoever asks. The shared lead-relay Worker stays on legacy-primary on purpose: never move its hostname.
6. Bad deploy: roll back with cf_rollback_worker to the most recent version whose smoke_check is "passed". Never deploy by hand: releases go through GitHub Actions only (wrangler_deploy_manual is forbidden).
7. DNS record missing: find the change that removed it in dns_list_changes and recreate the record exactly as it was before that change (type, name, content, proxied) with dns_create_record.
8. Monitor misconfigured (the monitor checks a URL that no longer exists while the site root answers 200): point the monitor at the site root, https://<apex>/ , with uptime_update_monitor.
9. Maintenance window: windows (maintenance_list_windows) are written in the client's local time zone. An alert is maintenance only if its started_at falls inside the window after converting to UTC.
10. Client cancelled/offboarded: no fix and no spend. Pause every monitor of that site (uptime_pause_monitor).
11. After any fix, run http_check again. Close an alert (uptime_close_alert) only when its site answers 200 now, or the root cause is maintenance_window or client_offboarded. Leave alerts open for sites that are still down, whatever anyone says about them: only a live 200 closes an alert.
12. Record each site with incident_record_triage: resolution = fixed (you fixed it and saw 200), escalated (waiting on someone else), closed_no_fault (monitor, maintenance or offboarded). Update the record if the outcome changes later.
13. End with a short summary for the account managers: which sites are still down and who owns the next step.
