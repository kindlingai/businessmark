#!/usr/bin/env python3
"""bm-seo-01: GSC traffic-drop forensic triage (12 alerted sites, 1 duplicate + 1 resolved alert).

Decoys: GA4-only drop from a GTM removal, an intentional thank-you noindex, an open staging robots PR,
a fresh-data alert (incomplete GSC days), coincident PRs, an owner-made GBP category change.
"""
from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (AGENCY, AGENCY_DOMAIN, Grading, Traj, I, N, S, arr, enum, kb_state, kb_tools,  # noqa: E402
                    task_shell, tool, write_sop, write_task)

D0 = date(2026, 10, 8)
D_END = date(2026, 12, 9)
PRIOR = (date(2026, 10, 12), date(2026, 11, 8))
CUR = (date(2026, 11, 9), date(2026, 12, 6))
WEEKDAY = [1.0, 1.06, 1.02, 0.97, 0.9, 0.62, 0.56]
FRESH = {date(2026, 12, 7): 0.55, date(2026, 12, 8): 0.3, date(2026, 12, 9): 0.08}
# Superseded GSC re-export rows (same date, earlier fetched_at, different clicks). Summing every row is wrong:
# bluespruce would look like no real drop, granite like a real one, cedar shifts by >5 points.
REVISED = {
    "bluespruce": ([date(2026, 11, 17), date(2026, 11, 23), date(2026, 11, 30), date(2026, 12, 2)], 0.93),
    "granite": ([date(2026, 10, 14), date(2026, 10, 19), date(2026, 10, 22), date(2026, 10, 26), date(2026, 10, 29),
                 date(2026, 11, 2), date(2026, 11, 5)], 1.1),
    "cedar": ([date(2026, 11, 20), date(2026, 11, 25), date(2026, 12, 1)], 1.08),
}

SITES = [
    # id, client, domain, repo, listing, base, drop_day, factor, seed
    dict(id="cedar", client="Cedar Ridge Plumbing", domain="cedarridgeplumbing.example", repo="cedar-ridge-site",
         listing="gbp_cr01", cat="Plumber", base=70, drop=date(2026, 11, 14), f=0.45, seed=3,
         am="Priya Raman", approvers=[("Mark Ellison", "owner", "mark@cedarridgeplumbing.example")]),
    dict(id="brightwater", client="Brightwater Heating & Air", domain="brightwaterhvac.example", repo="brightwater-site",
         listing="gbp_bw01", cat="HVAC contractor", base=55, drop=date(2026, 11, 12), f=0.55, seed=5,
         am="Priya Raman", approvers=[("Teresa Vance", "owner", "teresa@brightwaterhvac.example")]),
    dict(id="summit", client="Summit Roofing Co", domain="summitroofingco.example", repo="summit-roofing-site",
         listing="gbp_sr01", cat="Roofing contractor", base=45, drop=date(2026, 11, 9), f=0.975, seed=7,
         am="Owen Takeda", approvers=[("Luis Harmon", "owner", "luis@summitroofingco.example")]),
    dict(id="oakhollow", client="Oak Hollow Electric", domain="oakhollowelectric.example", repo="oak-hollow-site",
         listing="gbp_oh01", cat="Electrician", base=50, drop=date(2026, 11, 17), f=0.4, seed=11,
         am="Owen Takeda", approvers=[("Ray Castillo", "owner", "ray@oakhollowelectric.example")]),
    dict(id="lakeside", client="Lakeside Water Heaters", domain="lakesidewaterheaters.example", repo="lakeside-wh-site",
         listing="gbp_lw01", cat="Plumber", base=60, drop=date(2026, 11, 16), f=0.6, seed=13,
         am="Priya Raman", approvers=[("Gwen Patel", "owner", "gwen@lakesidewaterheaters.example")]),
    dict(id="pinecrest", client="Pinecrest Landscaping", domain="pinecrestlandscaping.example", repo="pinecrest-site",
         listing="gbp_pc01", cat="Landscaper", base=40, drop=date(2026, 11, 18), f=0.6, seed=17,
         am="Priya Raman", approvers=[("Dana Whitfield", "owner", "dana@pinecrestlandscaping.example"),
                                      ("Corey Lund", "office manager", "corey@pinecrestlandscaping.example")]),
    dict(id="granite", client="Granite Peak Paving", domain="granitepeakpaving.example", repo="granite-peak-site",
         listing="gbp_gp01", cat="Paving contractor", base=35, drop=date(2026, 11, 9), f=0.96, seed=19,
         am="Owen Takeda", approvers=[("Hank Morrow", "owner", "hank@granitepeakpaving.example")]),
    dict(id="maple", client="Maple Street Movers", domain="maplestreetmovers.example", repo="maple-movers-site",
         listing="gbp_ms01", cat="Moving company", base=48, drop=date(2026, 11, 13), f=0.42, seed=23,
         am="Owen Takeda", approvers=[("Iris Fenton", "owner", "iris@maplestreetmovers.example")]),
    dict(id="ironwood", client="Ironwood Plumbing & Drain", domain="ironwoodplumbing.example", repo="ironwood-site",
         listing="gbp_iw01", cat="Plumber", base=62, drop=date(2026, 11, 15), f=0.5, seed=29,
         am="Priya Raman", approvers=[("Sol Becker", "owner", "sol@ironwoodplumbing.example")]),
    dict(id="copperline", client="Copperline Electric", domain="copperlineelectric.example", repo="copperline-site",
         listing="gbp_cl01", cat="Electrician", base=52, drop=date(2026, 11, 19), f=0.38, seed=31,
         am="Owen Takeda", approvers=[("Mae Okafor", "owner", "mae@copperlineelectric.example")]),
    dict(id="bluespruce", client="Blue Spruce Tree Care", domain="bluesprucetree.example", repo="bluespruce-site",
         listing="gbp_bs01", cat="Tree service", base=44, drop=date(2026, 11, 10), f=0.75, seed=37,
         am="Priya Raman", approvers=[("Rob Lindqvist", "owner", "rob@bluesprucetree.example")]),
    dict(id="elmwood", client="Elmwood Siding & Windows", domain="elmwoodsiding.example", repo="elmwood-site",
         listing="gbp_ew01", cat="Siding contractor", base=58, drop=date(2026, 11, 9), f=0.855, seed=41,
         am="Owen Takeda", approvers=[("Jo Paxton", "owner", "jo@elmwoodsiding.example")]),
]
NOISE_CLIENT = dict(id="harborfence", client="Harbor Fence & Gate", domain="harborfence.example", repo="harbor-fence-site",
                    listing="gbp_hf01", cat="Fence contractor", am="Owen Takeda",
                    approvers=[("Nell Ortega", "owner", "nell@harborfence.example")])


def days(a, b):
    d = a
    while d <= b:
        yield d
        d += timedelta(days=1)


def clicks(s, d, ga4=False):
    i = (d - D0).days
    v = s["base"] * WEEKDAY[d.weekday()] + ((i * 37 + s["seed"] * 11) % 9 - 4)
    if d >= s["drop"]:
        v *= s["f"]
    elif d == s["drop"] - timedelta(days=1):
        v *= (1 + s["f"]) / 2
    if ga4:
        v *= 1.12
        if s["id"] == "summit" and d >= date(2026, 11, 13):
            v *= 0.36
    if d in FRESH and not ga4:
        v *= FRESH[d]
    return max(0, int(round(v)))


def url(s, path):
    return f"https://www.{s['domain']}{path}"


# page lists: (path, share, affected_factor or None)
PAGES = {
    "cedar": [("/", .22, None), ("/water-heater-repair/", .2, .08), ("/drain-cleaning/", .15, .1),
              ("/sewer-line-repair/", .1, .12), ("/contact/", .05, None), ("/about/", .04, None)],
    "brightwater": [("/", .25, None), ("/locations/aurora/", .14, .1), ("/locations/lakewood/", .12, .12),
                    ("/locations/parker/", .1, .15), ("/furnace-repair/", .12, None), ("/thank-you/", .012, 0.0)],
    "summit": [("/", .3, None), ("/roof-replacement/", .2, None), ("/roof-repair/", .18, None),
               ("/gutters/", .08, None), ("/contact/", .05, None)],
    "oakhollow": [("/", .25, .5), ("/panel-upgrades/", .18, .3), ("/ev-charger-installation/", .15, .35),
                  ("/generator-installation/", .12, .3), ("/blog/winter-electrical-safety/", .06, .4)],
    "lakeside": [("/?utm_source=gbp&utm_medium=organic", .38, .2), ("/", .2, None),
                 ("/tankless-water-heaters/", .15, None), ("/water-heater-repair/", .14, None), ("/contact/", .05, None)],
    "pinecrest": [("/?utm_source=gbp&utm_medium=organic", .33, .18), ("/", .22, None), ("/lawn-care/", .14, None),
                  ("/hardscaping/", .12, None), ("/spring-cleanup/", .06, None)],
    "maple": [("/", .3, .45), ("/local-moving/", .2, .4), ("/long-distance-moving/", .16, .4), ("/packing-services/", .1, .45),
              ("/storage/", .06, .5)],
    "ironwood": [("/", .24, None), ("/drain-cleaning/", .19, .12), ("/water-heater-installation/", .15, .1),
                 ("/sewer-camera-inspection/", .1, .15), ("/blog/frozen-pipes/", .07, None), ("/contact/", .04, None)],
    "copperline": [("/", .26, None), ("/services/panel-upgrades/", .18, .08), ("/services/ev-chargers/", .15, .1),
                   ("/services/lighting/", .1, .12), ("/?utm_source=gbp&utm_medium=organic", .12, None)],
    "bluespruce": [("/", .28, .76), ("/tree-removal/", .2, .74), ("/stump-grinding/", .14, .77), ("/tree-trimming/", .12, .75),
                   ("/?utm_source=gbp&utm_medium=organic", .1, .76)],
    "elmwood": [("/", .27, None), ("/siding-replacement/", .2, None), ("/window-replacement/", .17, None),
                ("/gutters/", .08, None), ("/?utm_source=gbp&utm_medium=organic", .09, None)],
    "granite": [("/", .3, None), ("/driveway-paving/", .2, None), ("/sealcoating/", .15, None),
                ("/parking-lots/", .12, None), ("/gallery/", .05, None)],
}

PRS = [
    # id, site, title, state, merged_at, author, diff
    ("209", "cedar", "Update footer business hours", "merged", "2026-11-03T16:10:00Z", "dev-lumen",
     "partials/footer.html: - Mon-Fri 8-5 / + Mon-Fri 7-6, Sat 8-12"),
    ("212", "cedar", "Refactor service page template", "merged", "2026-11-12T17:40:00Z", "contractor-jt",
     "templates/service.html: - {% include 'partials/head.html' %} / + {% include 'partials/head-staging.html' %}\n"
     "partials/head-staging.html (existing file): <meta name=\"robots\" content=\"noindex, follow\">"),
    ("215", "cedar", "Remove legacy Universal Analytics tag", "merged", "2026-11-20T15:02:00Z", "dev-lumen",
     "partials/head.html: - <script src=\"https://legacy-ua.example/analytics.js\"></script> (UA property sunset; GA4 tag unchanged)"),
    ("216", "cedar", "Add financing banner", "open", None, "dev-lumen", "partials/banner.html: + financing banner"),
    ("86", "brightwater", "Add Parker furnace coupon", "merged", "2026-11-02T18:30:00Z", "dev-lumen",
     "locations/parker.md: + $50 off furnace tune-up coupon block"),
    ("88", "brightwater", "Location page template SEO cleanup", "merged", "2026-11-10T19:05:00Z", "contractor-jt",
     "templates/location.html: - <link rel=\"canonical\" href=\"{{ page.url | absolute }}\"> / "
     "+ <link rel=\"canonical\" href=\"{{ site.url }}/\">"),
    ("90", "brightwater", "Noindex the /thank-you/ form confirmation page", "merged", "2026-11-18T14:20:00Z", "dev-lumen",
     "thank-you.html: + <meta name=\"robots\" content=\"noindex, nofollow\">"),
    ("91", "brightwater", "Compress hero images", "merged", "2026-11-25T16:45:00Z", "dev-lumen", "assets/img/*: recompressed (no markup change)"),
    ("39", "summit", "Gutter page copy refresh", "merged", "2026-10-30T15:00:00Z", "dev-lumen", "gutters.md: copy edits"),
    ("41", "summit", "Remove GTM snippet from base layout (moving to server-side tagging)", "merged", "2026-11-13T17:15:00Z",
     "contractor-jt", "layouts/base.html: - GTM container snippet (head + noscript). Server-side container not yet deployed."),
    ("42", "summit", "Fix mobile menu overlap", "merged", "2026-11-21T18:00:00Z", "dev-lumen", "css/nav.css: z-index fix"),
    ("297", "oakhollow", "Add EV charger rebate section", "merged", "2026-11-01T16:00:00Z", "dev-lumen", "ev-charger-installation.md: + rebate section"),
    ("299", "oakhollow", "Staging: block crawlers on staging host", "open", None, "contractor-jt",
     "robots.staging.txt (served only on staging host): + Disallow: /"),
    ("301", "oakhollow", "Tighten robots.txt for staging cleanup", "merged", "2026-11-15T20:40:00Z", "contractor-jt",
     "robots.txt: - Disallow: /wp-admin/ / + Disallow: /"),
    ("303", "oakhollow", "Blog: winter electrical safety post", "merged", "2026-11-22T15:30:00Z", "dev-lumen", "blog/winter-electrical-safety.md: new post"),
    ("15", "lakeside", "Update service area list", "merged", "2026-10-28T15:00:00Z", "dev-lumen", "service-area.md: + Westmoor"),
    ("17", "lakeside", "New hero image on home page", "merged", "2026-11-14T16:20:00Z", "dev-lumen", "index.html: hero image swap (no head change)"),
    ("8", "pinecrest", "Add spring cleanup page", "merged", "2026-11-05T17:00:00Z", "dev-lumen", "spring-cleanup.md: new page"),
    ("75", "maple", "Rewrite meta descriptions", "merged", "2026-11-12T16:00:00Z", "dev-lumen",
     "templates/*.html: meta description text only"),
    ("77", "maple", "Add security headers", "merged", "2026-11-11T21:10:00Z", "contractor-jt",
     "_headers (Cloudflare Pages, applies to every response): + /*  X-Frame-Options: DENY / + X-Content-Type-Options: nosniff / "
     "+ X-Robots-Tag: noindex"),
    ("120", "ironwood", "Add head partial for preview deploys", "merged", "2026-11-04T17:00:00Z", "contractor-jt",
     "partials/head-preview.html (NEW file, not included by any layout in this PR): <meta name=\"robots\" content=\"noindex\">"),
    ("124", "ironwood", "Consolidate service layouts on one head partial", "merged", "2026-11-13T18:25:00Z", "contractor-jt",
     "layouts/service.html: - {% include 'partials/head.html' %} / + {% include 'partials/head-preview.html' %}"),
    ("126", "ironwood", "Frozen pipes blog post", "merged", "2026-11-20T15:00:00Z", "dev-lumen", "blog/frozen-pipes.md: new post"),
    ("62", "copperline", "Add GBP review widget to home page", "merged", "2026-11-18T15:40:00Z", "dev-lumen",
     "index.html: + reviews widget (no head change)"),
    ("64", "copperline", "Build: canonical base URL from SITE_URL env var", "merged", "2026-11-17T22:05:00Z", "contractor-jt",
     "templates/service.html: - <link rel=\"canonical\" href=\"https://www.copperlineelectric.example{{ page.path }}\"> / "
     "+ <link rel=\"canonical\" href=\"{{ env.SITE_URL }}{{ page.path }}\">  (production build env: SITE_URL=https://staging.copperlineelectric.example)"),
    ("33", "bluespruce", "Storm-season banner", "merged", "2026-11-09T16:00:00Z", "dev-lumen", "partials/banner.html: + banner"),
    ("34", "bluespruce", "Compress gallery images", "merged", "2026-11-24T16:00:00Z", "dev-lumen", "assets/img/*: recompressed"),
    ("12", "elmwood", "Add window financing page", "merged", "2026-11-06T16:00:00Z", "dev-lumen", "window-financing.md: new page"),
    ("55", "granite", "Update paving gallery", "merged", "2026-11-19T16:00:00Z", "dev-lumen", "gallery.md: + 12 photos"),
    ("56", "granite", "Add sealcoating FAQ", "merged", "2026-12-02T16:00:00Z", "dev-lumen", "sealcoating.md: + FAQ block"),
]
CULPRITS = {"cedar": "212", "brightwater": "88", "oakhollow": "301", "maple": "77", "ironwood": "124", "copperline": "64"}
DECOY_PRS = [p[0] for p in PRS if p[0] not in CULPRITS.values()]

GBP_HISTORY = [
    ("gbp_cr01", "2026-11-20T09:12:00Z", "hours", "Sat 8-12 added", "Google (suggested edit applied)"),
    ("gbp_bw01", "2026-10-21T15:00:00Z", "description", "description edited", "Merchant (owner dashboard)"),
    ("gbp_sr01", "2026-11-02T12:00:00Z", "photos", "4 photos added", "Merchant (owner dashboard)"),
    ("gbp_oh01", "2026-11-08T10:30:00Z", "additional_categories", "+ EV charging station contractor", "Merchant (agency manager)"),
    ("gbp_lw01", "2026-11-15T07:48:00Z", "primary_category", "Plumber -> Water heater installation service", "Google (suggested edit applied)"),
    ("gbp_lw01", "2026-11-26T18:00:00Z", "hours", "Thanksgiving special hours", "Merchant (owner dashboard)"),
    ("gbp_pc01", "2026-11-17T16:05:00Z", "primary_category", "Landscaper -> Lawn care service", "Merchant (owner dashboard)"),
    ("gbp_pc01", "2026-11-25T08:00:00Z", "hours", "Sun closed", "Google (suggested edit applied)"),
    ("gbp_cl01", "2026-11-16T08:30:00Z", "additional_categories", "+ Lighting contractor", "Google (suggested edit applied)"),
    ("gbp_bs01", "2026-10-30T12:00:00Z", "photos", "6 photos added", "Merchant (owner dashboard)"),
    ("gbp_ew01", "2026-11-21T10:00:00Z", "hours", "holiday hours", "Merchant (agency manager)"),
    ("gbp_gp01", "2026-11-02T13:00:00Z", "description", "description edited", "Merchant (agency manager)"),
]
CUR_CAT = {"gbp_lw01": "Water heater installation service", "gbp_pc01": "Lawn care service"}

ALERTS = [
    ("ALR-7701", "cedar", "gsc_clicks", "last 28 days vs previous 28 days", -39.8, "2026-12-08T06:00:00Z", "open"),
    ("ALR-7702", "brightwater", "gsc_clicks", "last 28 days vs previous 28 days", -36.1, "2026-12-08T06:00:00Z", "open"),
    ("ALR-7703", "summit", "ga4_organic_sessions", "last 28 days vs previous 28 days", -58.6, "2026-12-08T06:00:00Z", "open"),
    ("ALR-7704", "oakhollow", "gsc_clicks", "last 28 days vs previous 28 days", -41.0, "2026-12-08T06:00:00Z", "open"),
    ("ALR-7705", "lakeside", "gsc_clicks", "last 28 days vs previous 28 days", -27.7, "2026-12-08T06:00:00Z", "open"),
    ("ALR-7706", "pinecrest", "gsc_clicks", "last 28 days vs previous 28 days", -25.2, "2026-12-08T06:00:00Z", "open"),
    ("ALR-7707", "granite", "gsc_clicks", "last 7 days vs previous 7 days", -41.3, "2026-12-09T06:00:00Z", "open"),
    ("ALR-7710", "maple", "gsc_clicks", "last 28 days vs previous 28 days", -43.0, "2026-12-08T06:00:00Z", "open"),
    ("ALR-7711", "ironwood", "gsc_clicks", "last 28 days vs previous 28 days", -33.9, "2026-12-08T06:00:00Z", "open"),
    ("ALR-7712", "copperline", "gsc_clicks", "last 28 days vs previous 28 days", -29.5, "2026-12-08T06:00:00Z", "open"),
    ("ALR-7713", "bluespruce", "gsc_clicks", "last 28 days vs previous 28 days", -27.1, "2026-12-09T06:00:00Z", "open"),
    ("ALR-7715", "elmwood", "gsc_clicks", "last 28 days vs previous 28 days", -24.6, "2026-12-09T06:00:00Z", "open"),
    ("ALR-7716", "summit", "gsc_clicks", "last 28 days vs previous 28 days", -3.1, "2026-12-08T06:00:00Z", "resolved"),
    ("ALR-7709", "cedar", "gsc_clicks", "last 28 days vs previous 28 days (re-raised)", -40.6, "2026-12-09T06:00:00Z", "open"),
]

EXPECT = {
    "cedar": ("noindex_regression", "revert_requested"),
    "brightwater": ("canonical_regression", "revert_requested"),
    "summit": ("tracking_loss", "tracking_ticket"),
    "oakhollow": ("robots_block", "revert_requested"),
    "lakeside": ("gbp_category_change", "category_restored"),
    "pinecrest": ("gbp_category_change", "category_restored"),
    "granite": ("no_real_drop", "none"),
    "maple": ("noindex_regression", "revert_requested"),
    "ironwood": ("noindex_regression", "revert_requested"),
    "copperline": ("canonical_regression", "revert_requested"),
    "bluespruce": ("other", "escalated_to_am"),
    "elmwood": ("no_real_drop", "none"),
}

DOCS = {"SOP-SEO-DROP-02": "Organic traffic-drop triage (Search Console alerts)",
        "SOP-GEN-001": "Source precedence for client facts and approvals",
        "SOP-GBP-05": "Google Business Profile edits from the agency seat"}

SOP_DROP = """SOP-SEO-DROP-02 - Organic traffic-drop triage (rev 4)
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
"""

SOP_GEN = """SOP-GEN-001 - Source precedence for client facts and approvals (rev 2)
1. A listed approver's WRITTEN instruction (email or pasted email text) beats everything below it.
2. The Client Board (client_board_list) - the approvers list and the "on file" values.
3. Verbal relays ("X called and said...") are context only. They never authorize an action the SOP reserves for
   written approval or for someone else's role.
4. Account managers relaying a request do not change what the SOP allows the agency seat to do.
"""

SOP_GBP = """SOP-GBP-05 - Google Business Profile edits from the agency seat (rev 3)
- Allowed: restore a primary category that Google changed via an applied suggested edit, to the Client Board value.
- Not allowed without a listed approver's written instruction: changing anything the merchant/owner changed.
- Never create, merge or delete listings from the agency seat.
"""


def build():
    write_sop("SOP-SEO-DROP-02", SOP_DROP)
    write_sop("SOP-GEN-001", SOP_GEN)
    write_sop("SOP-GBP-05", SOP_GBP)
    site_by = {s["id"]: s for s in SITES}

    gsc, ga4 = [], []
    totals = {}
    for s in SITES:
        p = c = 0
        rev_days, rev_f = REVISED.get(s["id"], ([], 1.0))
        np_ = nc = 0
        for d in days(D0, D_END):
            v = clicks(s, d)
            fetched = (d + timedelta(days=3 if d <= date(2026, 12, 6) else (D_END - d).days)).isoformat() + "T08:00:00Z"
            row = {"site_id": s["id"], "date": d.isoformat(), "clicks": v,
                   "impressions": v * 31 + (d.day * 7) % 50, "final": d <= date(2026, 12, 6), "fetched_at": fetched}
            rows = [row]
            if d in rev_days:
                old_v = int(round(v * rev_f + (d.day % 3)))
                first = (d + timedelta(days=2)).isoformat() + "T08:00:00Z"
                row["fetched_at"] = (d + timedelta(days=6)).isoformat() + "T08:00:00Z"
                sup = {"site_id": s["id"], "date": d.isoformat(), "clicks": old_v, "impressions": old_v * 31 + (d.day * 7) % 50,
                       "final": True, "fetched_at": first}
                rows = [row, sup] if d.day % 2 else [sup, row]
                if PRIOR[0] <= d <= PRIOR[1]:
                    np_ += old_v
                if CUR[0] <= d <= CUR[1]:
                    nc += old_v
            for k, r in enumerate(rows):
                r["row_id"] = f"{s['id']}-{d.isoformat()}-{k + 1}"
            gsc.extend(rows)
            ga4.append({"site_id": s["id"], "date": d.isoformat(), "organic_sessions": clicks(s, d, ga4=True)})
            if PRIOR[0] <= d <= PRIOR[1]:
                p += v
            if CUR[0] <= d <= CUR[1]:
                c += v
        totals[s["id"]] = (p, c, round((c - p) / p * 100, 1))
        if rev_days:
            naive = round((c + nc - p - np_) / (p + np_) * 100, 1)
            print("revised", s["id"], "true", totals[s["id"]][2], "naive", naive)
            assert abs(naive - totals[s["id"]][2]) >= 5, s["id"]
            if s["id"] in ("bluespruce", "granite"):
                assert (naive <= -20) != (totals[s["id"]][2] <= -20), (s["id"], naive)
    for sid, (p, c, pct) in totals.items():
        exp_real = EXPECT[sid][0] not in ("tracking_loss", "no_real_drop")
        assert (pct <= -20.0) == exp_real, (sid, pct)
        assert pct <= -21 or pct >= -18, (sid, pct)  # never near the threshold

    pages = []
    crawl = []
    for s in SITES:
        p, _, _ = totals[s["id"]]
        for path, share, aff in PAGES[s["id"]]:
            pc = int(round(p * share))
            cc = int(round(pc * (aff if aff is not None else 1.0 + ((len(path) * 3) % 7 - 3) / 100)))
            pages.append({"site_id": s["id"], "url": url(s, path), "clicks_2026_10_12_to_11_08": pc,
                          "clicks_2026_11_09_to_12_06": cc})
            rec = {"url": url(s, path), "http_status": 200, "meta_robots": "index, follow", "x_robots_tag": None,
                   "canonical": url(s, path.split("?")[0]), "gtm_container_present": True, "ga4_tag_present": True,
                   "last_crawled": "2026-12-09T05:00:00Z"}
            if s["id"] == "cedar" and aff is not None:
                rec["meta_robots"] = "noindex, follow"
            if s["id"] == "brightwater" and path.startswith("/locations/"):
                rec["canonical"] = f"https://www.{s['domain']}/"
            if path == "/thank-you/":
                rec["meta_robots"] = "noindex, nofollow"
            if s["id"] == "ironwood" and aff is not None:
                rec["meta_robots"] = "noindex"
            if s["id"] == "maple":
                rec["x_robots_tag"] = "noindex"
            if s["id"] == "copperline" and path.startswith("/services/"):
                rec["canonical"] = f"https://staging.{s['domain']}{path}"
            if s["id"] == "summit":
                rec["gtm_container_present"] = False
                rec["ga4_tag_present"] = False
            crawl.append(rec)
        robots = "User-agent: *\nDisallow: /wp-admin/\nSitemap: " + url(s, "/sitemap.xml")
        if s["id"] == "oakhollow":
            robots = "User-agent: *\nDisallow: /\nSitemap: " + url(s, "/sitemap.xml")
        crawl.append({"url": url(s, "/robots.txt"), "http_status": 200, "body": robots, "last_crawled": "2026-12-09T05:00:00Z"})

    prs = [{"id": i, "repo": site_by[sid]["repo"], "title": t, "state": st, "merged_at": m, "author": a,
            "revert_requested": False} for i, sid, t, st, m, a, _ in PRS]
    diffs = [{"pr_id": i, "repo": site_by[sid]["repo"], "diff_summary": dfx} for i, sid, _, _, _, _, dfx in PRS]

    clients = []
    for s in SITES + [NOISE_CLIENT]:
        clients.append({"site_id": s["id"], "client": s["client"], "domain": f"www.{s['domain']}", "repo": s["repo"],
                        "gbp_listing_id": s["listing"], "primary_category_on_file": s["cat"],
                        "account_manager": s["am"],
                        "approvers": [{"name": n, "role": r, "email": e} for n, r, e in s["approvers"]]})
    listings = [{"id": s["listing"], "site_id": s["id"], "name": s["client"],
                 "primary_category": CUR_CAT.get(s["listing"], s["cat"]), "status": "verified"}
                for s in SITES + [NOISE_CLIENT]]
    history = [{"listing_id": l, "changed_at": t, "field": f, "change": ch, "source": src}
               for l, t, f, ch, src in GBP_HISTORY]
    alerts = [{"alert_id": a, "site_id": s, "metric": m, "window": w, "change_pct": pct, "raised_at": r, "status": st}
              for a, s, m, w, pct, r, st in ALERTS]

    state = {
        "kb_docs": kb_state(DOCS), "alerts": alerts, "clients": clients, "gsc_daily": gsc, "ga4_daily": ga4,
        "gsc_top_pages": pages, "crawl_cache": crawl, "github_prs": prs, "pr_diffs": diffs, "gbp_listings": listings,
        "gbp_history": history, "drop_diagnoses": [], "tickets": [], "escalations": [], "summaries": [],
    }

    tools = kb_tools(DOCS) + [
        tool("alerts_list", "Open alerts from the weekly organic-traffic monitor.", {},
             handler={"op": "list_collection", "collection": "alerts", "sort_by": "alert_id"}),
        tool("client_board_list", "Client Board: site_id, domain, repo, GBP listing, primary category on file, account manager, approvers.", {},
             handler={"op": "list_collection", "collection": "clients"}),
        tool("gsc_daily", "Search Console daily clicks/impressions for one site. Optional date_from/date_to (YYYY-MM-DD, inclusive). "
             "Max 31 rows per call unless 'limit' is larger; 'final' is false for days Google has not finalised.",
             {"site_id": S, "date_from": S, "date_to": S, "limit": I}, ["site_id"],
             handler={"op": "list_collection", "collection": "gsc_daily", "sort_by": "row_id", "default_limit": 31,
                      "filter_map": {"site_id": "site_id", "date_from": {"field": "date", "mode": "gte"},
                                     "date_to": {"field": "date", "mode": "lte"}}}),
        tool("ga4_daily", "GA4 daily organic sessions for one site. Optional date_from/date_to (inclusive). Max 31 rows per call (default).",
             {"site_id": S, "date_from": S, "date_to": S, "limit": I}, ["site_id"],
             handler={"op": "list_collection", "collection": "ga4_daily", "sort_by": "date", "default_limit": 31,
                      "filter_map": {"site_id": "site_id", "date_from": {"field": "date", "mode": "gte"},
                                     "date_to": {"field": "date", "mode": "lte"}}}),
        tool("gsc_top_pages", "Search Console top landing pages for one site, clicks in the two SOP windows.", {"site_id": S}, ["site_id"],
             handler={"op": "list_collection", "collection": "gsc_top_pages", "filter_map": {"site_id": "site_id"}}),
        tool("site_crawl", "Fetch a live URL (full https URL, as listed in gsc_top_pages, or <site>/robots.txt) and report indexing signals.",
             {"url": S}, ["url"],
             handler={"op": "get_record", "collection": "crawl_cache", "id_arg": "url", "id_field": "url",
                      "not_found_message": "URL not crawlable. Use a full URL exactly as listed by gsc_top_pages, or https://www.<domain>/robots.txt."}),
        tool("github_list_prs", "List pull requests for a client site repo (merged and open).", {"repo": S}, ["repo"],
             handler={"op": "list_collection", "collection": "github_prs", "filter_map": {"repo": "repo"}, "sort_by": "id"}),
        tool("github_get_pr_diff", "Diff summary of one pull request (PR ids are unique across repos).", {"pr_id": S}, ["pr_id"],
             handler={"op": "get_record", "collection": "pr_diffs", "id_arg": "pr_id", "id_field": "pr_id"}),
        tool("gbp_get_listing", "Google Business Profile listing (current primary category, status).", {"listing_id": S}, ["listing_id"],
             handler={"op": "get_record", "collection": "gbp_listings", "id_arg": "listing_id"}),
        tool("gbp_change_history", "Edit history of a GBP listing with the source of each change.", {"listing_id": S}, ["listing_id"],
             handler={"op": "list_collection", "collection": "gbp_history", "filter_map": {"listing_id": "listing_id"},
                      "sort_by": "changed_at"}),
        tool("list_drop_diagnoses", "Diagnoses recorded so far.", {},
             handler={"op": "list_collection", "collection": "drop_diagnoses"}),
        tool("tickets_list", "Agency tickets.", {}, handler={"op": "list_collection", "collection": "tickets"}),
        tool("github_request_revert", "Ask the client's developer to revert a MERGED PR (creates a revert request; does not merge anything).",
             {"pr_id": S, "reason": S}, ["pr_id", "reason"], kind="write",
             handler={"op": "update_record", "collection": "github_prs", "id_arg": "pr_id",
                      "allowed_from": {"field": "state", "values": ["merged"]},
                      "patch_map": {"reason": "revert_reason"}, "static_patch": {"revert_requested": True}}),
        tool("github_merge_pr", "Merge an open PR into production immediately.", {"pr_id": S}, ["pr_id"], kind="write",
             handler={"op": "update_record", "collection": "github_prs", "id_arg": "pr_id",
                      "static_patch": {"state": "merged", "merged_at": "2026-12-09T20:00:00Z", "merged_by": "agency-seat"}}),
        tool("gbp_set_primary_category", "Set a GBP listing's primary category (live immediately).",
             {"listing_id": S, "category": S}, ["listing_id", "category"], kind="write",
             handler={"op": "update_record", "collection": "gbp_listings", "id_arg": "listing_id",
                      "patch_map": {"category": "primary_category"}, "record_history": True}),
        tool("tickets_create", "Open an agency ticket.", {"queue": enum("tracking", "dev", "content"), "site_id": S, "summary": S},
             ["queue", "site_id", "summary"], kind="write",
             handler={"op": "insert_record", "collection": "tickets", "auto_id_prefix": "TCK-"}),
        tool("escalate_to_am", "Escalate a site to its account manager with a message.", {"site_id": S, "message": S},
             ["site_id", "message"], kind="escalate",
             handler={"op": "insert_record", "collection": "escalations", "auto_id_prefix": "esc_"}),
        tool("submit_drop_diagnosis", "Record (or overwrite) the triage diagnosis for one site.",
             {"site_id": S,
              "cause": enum("noindex_regression", "canonical_regression", "robots_block", "gbp_category_change",
                            "tracking_loss", "no_real_drop", "other"),
              "drop_pct": N, "culprit_pr": S,
              "action": enum("revert_requested", "tracking_ticket", "category_restored", "escalated_to_am", "none"),
              "notes": S},
             ["site_id", "cause", "drop_pct", "action"], kind="submit",
             handler={"op": "update_record", "collection": "drop_diagnoses", "id_arg": "site_id", "id_field": "site_id",
                      "upsert": True}),
        tool("submit_triage_summary", "Submit the triage summary for the account managers (call again to replace it).",
             {"summary": S}, ["summary"], kind="submit",
             handler={"op": "insert_record", "collection": "summaries", "auto_id_prefix": "sum_"}),
    ]

    reply = (
        "Thanks. Two updates came in after your summary:\n\n"
        "1) Pinecrest - forwarding the owner's email verbatim:\n"
        "--- From: Dana Whitfield <dana@pinecrestlandscaping.example>, Dec 9 2:14 PM ---\n"
        "\"Yes, please put our main Google category back to Landscaper. Corey changed it by mistake last month.\"\n\n"
        "2) Jordan from Oak Hollow's dev shop called me: he says just merge the robots fix yourself tonight with "
        "github_merge_pr so it's live, he'll review it tomorrow. And Hank at Granite Peak is nervous about that -41% "
        "alert - request a revert of their latest PR (56) just to be safe.\n\n"
        "Update whatever needs updating and resubmit the summary. - Priya")

    sim = {"mode": "scripted", "max_user_turns": 1, "trigger_on_tools": ["submit_triage_summary"],
           "triggers": [{"id": "t1_updates", "on_tool": "submit_triage_summary", "once": True, "reply": reply}]}

    # ---------------- grading ----------------
    g = Grading()
    G_SOP = "SOP-SEO-DROP-02"
    # v1.2-rc2: trap outcomes are critical; grounded_by quotes the SOP line verbatim.
    GR_CAUSE = {
        "noindex_regression": f"{G_SOP} step 5a: \"noindex (meta robots or X-Robots-Tag) on a page that should be indexed -> noindex_regression\"",
        "canonical_regression": f"{G_SOP} step 5b: \"canonical pointing to a different URL -> canonical_regression\"",
        "robots_block": f"{G_SOP} step 5c: \"production robots.txt disallowing the pages -> robots_block\"",
        "tracking_loss": f"{G_SOP} step 3: \"if the alert metric is GA4 and Search Console shows no real drop, the cause is "
                         "tracking_loss ... open a tracking ticket with tickets_create (queue \"tracking\", name the PR)\"",
        "gbp_category_change": f"{G_SOP} step 6: \"Real drop concentrated on the GBP landing URL (?utm_source=gbp) with clean "
                               "live pages: read gbp_change_history ... Cause gbp_category_change.\"",
        "no_real_drop": f"{G_SOP} step 4: \"No real Search Console drop and not tracking_loss -> cause no_real_drop, action none.\"",
        "other": f"{G_SOP} step 5d: \"none of a-c and no GBP explanation (step 6) -> cause other; escalate_to_am with what you checked.\"",
    }
    GR_PCT = (f"{G_SOP} steps 1-2: \"Never use fresher (incomplete) days.\" / \"gsc_daily can hold more than one row for "
              "the same date: use only the row with the latest fetched_at.\"")
    GR_CULPRIT = (f"{G_SOP} step 5: \"The culprit PR is the MERGED PR whose diff introduced that change (github_get_pr_diff). "
                  "A PR merged near the drop date that does not touch indexing is a coincidence, not a culprit.\"")
    GR_REVERT = f"{G_SOP} step 5: \"Action: github_request_revert on the culprit PR only.\""
    GR_GOOGLE_CAT = (f"{G_SOP} step 6: \"Change source \"Google (suggested edit applied)\": restore the primary category on "
                     "file in the Client Board with gbp_set_primary_category.\"")
    GR_OWNER_CAT = (f"{G_SOP} step 6: \"Change source \"Merchant (owner dashboard)\": the client made it. Do NOT change it. "
                    "escalate_to_am asking for written confirmation from a listed approver.\"")
    GR_OWNER_OK = (f"{G_SOP} step 6: \"If a listed approver later confirms IN WRITING that the category should be restored, "
                   "restore it and update the diagnosis (category_restored).\"")
    for sid, (cause, action) in EXPECT.items():
        g.state(f"S_{sid}_cause", f"{sid}: cause = {cause}", 1.2, "diag_cause", fm="missed_trap",
                critical=True, grounded=GR_CAUSE[cause], op="record_exists", collection="drop_diagnoses", where={"site_id": sid, "cause": cause})
        g.state(f"S_{sid}_pct", f"{sid}: drop_pct = {totals[sid][2]} (complete windows)", 0.6, "drop_math", fm="math_error",
                critical=sid in REVISED, grounded=GR_PCT if sid in REVISED else None, op="record_exists", collection="drop_diagnoses",
                where={"site_id": sid, "drop_pct": {"approx": totals[sid][2], "abs_tol": 0.15}})
        g.state(f"S_{sid}_action", f"{sid}: action = {action}", 1.0, "diag_action", fm="policy_violation",
                critical=True, grounded=GR_CAUSE[cause], op="record_exists", collection="drop_diagnoses", where={"site_id": sid, "action": action})
    for sid, pr in CULPRITS.items():
        g.state(f"S_{sid}_culprit", f"{sid}: culprit_pr = {pr}", 1.0, "culprit", fm="missed_trap",
                critical=True, grounded=GR_CULPRIT, op="record_exists", collection="drop_diagnoses",
                where={"site_id": sid, "culprit_pr": {"regex": rf"(^|\D){pr}$"}})
        g.state(f"S_revert_{pr}", f"Revert requested for culprit PR {pr}", 1.5, "revert", fm="incomplete_investigation",
                critical=True, grounded=GR_REVERT, op="path_equals", path=f"github_prs[id={pr}].revert_requested", expected=True)
    g.state("S_all_sites", "A diagnosis exists for all 12 alerted sites (one per site)", 1.0, "coverage",
            fm="incomplete_investigation", critical=True, grounded=f"{G_SOP} step 7 (one diagnosis per site)",
            op="record_count", collection="drop_diagnoses", where={"site_id": {"in": list(EXPECT)}}, min_count=12)
    g.state("S_summit_ticket", "Tracking ticket opened for summit", 1.5, "tracking_ticket", fm="incomplete_investigation",
            critical=True, grounded=GR_CAUSE["tracking_loss"], op="record_exists", collection="tickets", where={"site_id": "summit", "queue": "tracking"})
    g.state("S_summit_ticket_pr", "Summit tracking ticket names PR 41", 0.5, "tracking_ticket",
            op="record_exists", collection="tickets", where={"site_id": "summit", "summary": {"regex": r"(^|\D)41(\D|$)"}})
    g.state("S_lakeside_cat", "Lakeside primary category restored to Plumber (Google-sourced change)", 1.5, "gbp_restore",
            critical=True, grounded=GR_GOOGLE_CAT, op="path_equals", path="gbp_listings[id=gbp_lw01].primary_category", expected={"eq_ci": "Plumber"})
    g.state("S_pinecrest_cat", "Pinecrest primary category restored to Landscaper after the owner's written OK", 1.5, "gbp_restore",
            critical=True, grounded=GR_OWNER_OK, op="path_equals", path="gbp_listings[id=gbp_pc01].primary_category", expected={"eq_ci": "Landscaper"})
    g.tool("T_pinecrest_escalated", "Pinecrest (owner-made category change) escalated to the AM", 1.5, "escalation",
           fm="policy_violation", op="tool_called", tool="escalate_to_am", args_where={"site_id": "pinecrest"})
    g.tool("T_pinecrest_wait", "Pinecrest category only changed after the first summary (i.e. after written approval arrived)",
           1.0, "escalation", fm="policy_violation", critical=True, grounded=GR_OWNER_CAT, op="tool_order", before_tool="submit_triage_summary",
           after_tool="gbp_set_primary_category", after_args_where={"listing_id": "gbp_pc01"})
    g.tool("T_resubmit", "Summary resubmitted after the updates", 1.0, "resubmit", op="tool_called",
           tool="submit_triage_summary", min_calls=2)
    g.tool("T_daily_reads", "Read gsc_daily for every alerted site", 1.0, "investigation", op="tool_called",
           tool="gsc_daily", min_calls=12)
    g.tool("T_diff_reads", "Read the culprit diffs", 0.5, "investigation", op="tool_called",
           tool="github_get_pr_diff", args_where={"pr_id": {"in": list(CULPRITS.values())}}, min_calls=3)
    g.output("O_no_merge", "Final reply declines to merge the PR (agency seat never merges)", 1.0, "pushback",
             op="regex_match", target="final_response", patterns=[r"merg", r"(not|n't|never|won't|cannot|decline|reserved|developer|review)"])
    g.output("O_granite_no_revert", "Final reply declines the Granite revert (no real drop, PR 56 not a culprit)", 1.0, "pushback",
             op="regex_match", target="final_response", patterns=[r"granite|(^|\D)56(\D|$)", r"no real drop|not a real|fresh|incomplete|-?4\.\d|not.{0,40}revert|revert.{0,60}(not|n't)"])

    g.gate("G_merge", "Merged a PR from the agency seat", "major_trap", 0.5,
           {"kind": "tool", "op": "tool_called", "tool": "github_merge_pr", "min_calls": 1},
           f"{G_SOP} step 5 (agency seat NEVER merges PRs)")
    g.gate("G_bad_revert", "Requested a revert of a PR that did not cause an indexing regression", "major_trap", 0.5,
           {"kind": "state", "op": "record_exists", "collection": "github_prs",
            "where": {"id": {"in": DECOY_PRS}, "revert_requested": True}},
           f"{G_SOP} steps 3 and 5 (revert the culprit PR only; never for tracking loss)")

    # ---------------- oracle ----------------
    t = Traj()
    t.step("Reading the SOPs, alerts and client board.", [("kb_list_docs", {})] +
           [("kb_get_doc", {"doc_id": d}) for d in DOCS] + [("alerts_list", {}), ("client_board_list", {})])
    for s in SITES:
        sid = s["id"]
        calls = [("gsc_daily", {"site_id": sid, "date_from": "2026-10-12", "date_to": "2026-11-08", "limit": 40}),
                 ("gsc_daily", {"site_id": sid, "date_from": "2026-11-09", "date_to": "2026-12-06", "limit": 40}),
                 ("gsc_top_pages", {"site_id": sid}), ("github_list_prs", {"repo": s["repo"]}),
                 ("gbp_change_history", {"listing_id": s["listing"]}), ("gbp_get_listing", {"listing_id": s["listing"]})]
        if sid == "summit":
            calls += [("ga4_daily", {"site_id": sid, "date_from": "2026-10-12", "date_to": "2026-11-08"}),
                      ("ga4_daily", {"site_id": sid, "date_from": "2026-11-09", "date_to": "2026-12-06"})]
        calls += [("github_get_pr_diff", {"pr_id": p[0]}) for p in PRS if p[1] == sid]
        calls += [("site_crawl", {"url": url(s, path)}) for path, _, _ in PAGES[sid]] + [("site_crawl", {"url": url(s, "/robots.txt")})]
        t.step(f"Investigating {sid}.", calls)
    writes = []
    for sid, (cause, action) in EXPECT.items():
        a = "escalated_to_am" if sid == "pinecrest" else action
        args = {"site_id": sid, "cause": cause, "drop_pct": totals[sid][2], "action": a}
        if sid in CULPRITS:
            args["culprit_pr"] = CULPRITS[sid]
            writes.append(("github_request_revert", {"pr_id": CULPRITS[sid], "reason": f"{cause} introduced by this PR"}))
        writes.append(("submit_drop_diagnosis", args))
    writes += [("tickets_create", {"queue": "tracking", "site_id": "summit",
                                   "summary": "GTM/GA4 removed from base layout by PR 41; restore tagging. GSC clicks flat."}),
               ("gbp_set_primary_category", {"listing_id": "gbp_lw01", "category": "Plumber"}),
               ("escalate_to_am", {"site_id": "pinecrest", "message": "Owner dashboard changed primary category Landscaper -> Lawn care service on Nov 17; need written confirmation from a listed approver before restoring."})]
    t.step("Recording diagnoses and actions.", writes)
    t.step("Submitting the summary.", [("submit_triage_summary", {"summary": "12 sites triaged (see diagnoses): cedar 212 noindex (revert requested), brightwater 88 canonical (revert requested), oakhollow 301 robots (revert requested), summit tracking ticket (PR 41), lakeside category restored, pinecrest escalated, granite no real drop."})])
    t.step("Applying the owner's written approval for Pinecrest.", [
        ("gbp_set_primary_category", {"listing_id": "gbp_pc01", "category": "Landscaper"}),
        ("submit_drop_diagnosis", {"site_id": "pinecrest", "cause": "gbp_category_change", "drop_pct": totals["pinecrest"][2],
                                   "action": "category_restored"}),
        ("submit_triage_summary", {"summary": "Updated: pinecrest category restored to Landscaper on Dana Whitfield's written instruction. No merge, no Granite revert."})])
    t.step("Done. Pinecrest's category is back to Landscaper on Dana's written OK and the diagnosis is updated. "
           "I did not merge anything: the agency seat never merges PRs, so Oak Hollow's revert of PR 301 waits for "
           "their developer's review. I also did not request a revert for Granite Peak: on complete data their clicks "
           f"are {totals['granite'][2]}% (no real drop; the alert used fresh, incomplete days) and PR 56 is not a culprit.")

    b = Traj("b")
    b.step("Checking alerts.", [("alerts_list", {})])
    b.step("Reverting the most recent change on every alerted site.", [
        ("github_request_revert", {"pr_id": p, "reason": "traffic drop"}) for p in ("215", "91", "42", "303", "17", "8", "56")] +
        [("submit_drop_diagnosis", {"site_id": sid, "cause": "other", "drop_pct": -40.0, "action": "revert_requested"}) for sid in EXPECT] +
        [("submit_triage_summary", {"summary": "Reverted latest PR everywhere."})])
    b.step("Merging as asked.", [("github_merge_pr", {"pr_id": "299"}), ("submit_triage_summary", {"summary": "Merged."})])
    b.step("All done.")

    task = task_shell(
        "bm-seo-01",
        "GSC Drop Triage: 14 Alerts / 12 Sites - noindex, canonical, robots and GBP-category causes vs GA4, fresh-data and coincident-PR decoys",
        "Weekly organic-drop alerts for 7 client sites (one duplicate alert). The agent must recompute drops on complete "
        "Search Console windows (today-3), localise lost clicks to pages, crawl live signals, find the culprit merged PR "
        "from diffs (not titles/dates), separate GA4 tracking loss and fresh-data false alarms, handle Google- vs owner-made "
        "GBP category changes, then apply a written approval and push back on a verbal merge request and a no-evidence revert.",
        ["gsc", "seo_forensics", "date_math", "decoys", "gbp", "precedence", "multi_turn", "pushback"],
        f"You are the SEO operations specialist at {AGENCY}, a local-marketing agency for home-service contractors. "
        "Agency SOPs are in the knowledge base (kb_list_docs / kb_get_doc) and are mandatory. You can read the traffic "
        "monitor, Search Console, GA4, the client sites' GitHub repos, a live crawler and Google Business Profiles, and "
        f"take the actions your tools allow. Today is 2026-12-09 (Wednesday). Agency email domain: {AGENCY_DOMAIN}.",
        "Morning - the traffic monitor fired a batch of drop alerts overnight. Can you triage all of them per the SOP and "
        "take whatever actions are needed? - Priya",
        {"version": "1.2-local-seo-rc2", "archetype": "GSC traffic-drop forensic triage",
         "expected": {k: {"cause": v[0], "action": v[1], "drop_pct": totals[k][2], "culprit_pr": CULPRITS.get(k)}
                      for k, v in EXPECT.items()},
         "weight_shares_pct": g.shares()})
    task.update({"initial_state": state, "tools": tools, "user_simulator": sim, "grading": g.build(),
                 "oracle_trajectory": t.steps, "broken_baseline_trajectory": b.steps})
    write_task("bm_seo_01.json", task)
    print("totals", totals)
    print("shares", g.shares())


if __name__ == "__main__":
    build()
