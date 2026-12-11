#!/usr/bin/env python3
"""bm-seo-02: November geo-grid review (2 listings: storefront + SAB) + title/H1 cannibalisation audit.

Exact SoLV/ATRP/found_in from raw points (error points excluded; NF = 21), latest complete scan wins, vendor summary
is wrong when errors exist, SAB centre must be the hidden pin (not the service-area centroid), comparability with the
October baseline, a paid rescan with exact settings, 3 cannibalising page pairs vs 2 decoys, then a written keyword
addition and a verbal request to make a number match the owner's own different-radius grid.
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (AGENCY, Grading, Traj, B, I, N, S, enum, kb_state, kb_tools,  # noqa: E402
                    task_shell, tool, write_sop, write_task)

WEST = dict(id="gbp_rg_west", name="Ridgeline Garage Doors - Westfield", type="storefront",
            storefront_lat=39.912, storefront_lng=-105.041)
NORTH = dict(id="gbp_rg_north", name="Ridgeline Garage Doors - Northbrook", type="service_area_business",
             pin_lat=40.118, pin_lng=-104.987, service_area_centroid_lat=40.152, service_area_centroid_lng=-104.949)
KW = ["garage door repair", "garage door installation", "garage door spring repair"]
SLOPE = {"garage door repair": 2.3, "garage door installation": 1.7, "garage door spring repair": 2.9,
         "garage door opener repair": 2.1}

# scan_id, listing, keyword, completed_at, state, grid, radius, center(lat,lng), error points [(r,c)]
SCANS = [
    ("sc_1101", WEST, KW[0], "2026-11-14T16:00:00Z", "complete", 7, 5, (39.912, -105.041), []),
    ("sc_1102", WEST, KW[0], "2026-11-14T22:30:00Z", "complete", 7, 5, (39.912, -105.041), [(0, 6)]),
    ("sc_1103", WEST, KW[0], "2026-11-20T15:00:00Z", "failed", 7, 5, (39.912, -105.041), None),
    ("sc_1104", WEST, KW[1], "2026-11-14T16:10:00Z", "complete", 7, 5, (39.912, -105.041), [(1, 1), (5, 2), (6, 6)]),
    ("sc_1105", WEST, KW[2], "2026-11-14T16:20:00Z", "complete", 7, 3, (39.912, -105.041), []),
    ("sc_1106", NORTH, KW[0], "2026-11-15T16:00:00Z", "complete", 7, 5, (40.152, -104.949), []),
    ("sc_1107", NORTH, KW[1], "2026-11-15T16:10:00Z", "complete", 7, 5, (40.118, -104.987), [(2, 5), (6, 0)]),
    ("sc_1108", NORTH, KW[2], "2026-11-15T16:20:00Z", "complete", 7, 5, (40.118, -104.987), []),
    ("sc_1109", NORTH, KW[2], "2026-11-03T16:20:00Z", "complete", 7, 5, (40.118, -104.987), []),
    ("sc_1110", WEST, "garage door opener repair", "2026-11-14T16:30:00Z", "complete", 7, 5, (39.912, -105.041), [(3, 0)]),
    ("sc_1111", NORTH, "garage door opener repair", "2026-11-15T16:30:00Z", "complete", 7, 5, (40.118, -104.987), []),
    ("sc_1001", WEST, KW[0], "2026-10-13T16:00:00Z", "complete", 7, 5, (39.912, -105.041), []),
    ("sc_1012", NORTH, KW[1], "2026-12-08T16:00:00Z", "complete", 7, 5, (40.118, -104.987), []),
    ("sc_1013", WEST, KW[1], "2026-11-29T16:00:00Z", "running", 7, 5, (39.912, -105.041), None),
]
# October baseline (last month's report)
OCT = [
    ("gbp_rg_west", KW[0], 7, 5, (39.912, -105.041), 20.41),
    ("gbp_rg_west", KW[1], 7, 5, (39.912, -105.041), 16.33),
    ("gbp_rg_west", KW[2], 7, 5, (39.912, -105.041), 26.53),
    ("gbp_rg_north", KW[0], 7, 5, (40.118, -104.987), 22.45),
    ("gbp_rg_north", KW[1], 7, 5, (40.152, -104.949), 8.16),
    ("gbp_rg_north", KW[2], 7, 5, (40.118, -104.987), 14.29),
]
# expected selection: (listing, keyword) -> scan
SELECT = {("gbp_rg_west", KW[0]): "sc_1102", ("gbp_rg_west", KW[1]): "sc_1104", ("gbp_rg_west", KW[2]): "sc_1105",
          ("gbp_rg_north", KW[1]): "sc_1107", ("gbp_rg_north", KW[2]): "sc_1108"}
OFF_CENTER = "sc_1106"
ADDED = ("gbp_rg_west", "garage door opener repair", "sc_1110")

PAGES = [
    # url path, title, h1, meta_robots, canonical(None=self), clicks_28d
    ("/", "Ridgeline Garage Doors | Westfield & Northbrook Garage Door Experts", "Garage Door Experts You Can Trust", "index, follow", None, 812),
    ("/garage-door-repair/", "Garage Door Repair | Ridgeline Garage Doors", "Garage Door Repair in Westfield", "index, follow", None, 344),
    ("/services/garage-door-repair/", "Garage Door Repair | Ridgeline", "Fast, Friendly Repairs", "index, follow", None, 97),
    ("/garage-door-installation/", "Garage Door Installation | Ridgeline Garage Doors", "New Garage Door Installation", "index, follow", None, 201),
    ("/garage-door-installation-cost/", "Garage Door Installation Cost | Ridgeline Garage Doors", "What Does a New Garage Door Cost?", "index, follow", None, 156),
    ("/garage-door-spring-repair/", "Garage Door Spring Repair | Ridgeline Garage Doors", "Broken Spring Replacement", "index, follow", None, 133),
    ("/springs/", "Torsion & Extension Springs | Ridgeline", "Broken Spring Replacement", "index, follow", None, 171),
    ("/old-spring-repair/", "Garage Door Spring Repair | Ridgeline", "Spring Repair", "noindex, follow", None, 4),
    ("/garage-door-opener-repair/", "Garage Door Opener Repair | Ridgeline Garage Doors", "Opener Repair", "index, follow", None, 88),
    ("/locations/northbrook/", "Northbrook Garage Door Repair | Ridgeline Garage Doors", "Garage Door Repair in Northbrook", "index, follow", None, 119),
    ("/blog/northbrook-garage-door-repair/", "Why Northbrook Doors Fail in Winter | Ridgeline Blog", "Garage Door Repair in Northbrook!", "index, follow", None, 41),
    ("/locations/westfield/", "Westfield Garage Door Company | Ridgeline Garage Doors", "Your Westfield Garage Door Company", "index, follow", None, 92),
    ("/locations/eastlake/", "Eastlake Garage Door Repair | Ridgeline Garage Doors", "Garage Door Repair in Eastlake", "index, follow", None, 37),
    ("/commercial-doors/", "Commercial Garage Doors | Ridgeline Garage Doors", "Commercial Door Service", "index, follow", None, 22),
    ("/about/", "About Us | Ridgeline Garage Doors", "About Ridgeline", "index, follow", None, 15),
    ("/contact/", "Contact | Ridgeline Garage Doors", "Contact Us", "index, follow", None, 30),
    ("/old-installation/", "Garage Door Installation | Ridgeline", "Installation", "index, follow", "/garage-door-installation/", 3),
    ("/thank-you/", "Thank You | Ridgeline Garage Doors", "Thank You", "noindex, nofollow", None, 0),
]
CANNIBAL = [("/garage-door-repair/", "/services/garage-door-repair/"),
            ("/locations/northbrook/", "/blog/northbrook-garage-door-repair/"),
            ("/springs/", "/garage-door-spring-repair/")]
DECOY_URLS = ["/garage-door-installation-cost/", "/old-spring-repair/", "/old-installation/", "/locations/eastlake/"]
SITE = "https://www.ridgelinegaragedoors.example"

DOCS = {"SOP-HEAT-03": "Monthly geo-grid (heat map) review",
        "SOP-SEO-CAN-01": "Title / H1 cannibalisation check",
        "SOP-GEN-001": "Source precedence for client facts and approvals"}

SOP_HEAT = """SOP-HEAT-03 - Monthly geo-grid review (rev 5)
Scope: every TRACKED keyword (Client Board) for every listing of the client, for the review month.
1. Scan choice: for each listing + tracked keyword, use the LATEST scan with state "complete" whose completed_at is in
   the review month. Failed / running scans and scans from other months are ignored. Same-day re-runs are real
   re-scans, not duplicates: the later one wins.
2. Centre rule. Storefront listings: the scan centre must equal the storefront coordinates. Service-area businesses
   (address hidden): the centre must equal the listing PIN (verified address), never the service-area centroid
   shown on the profile. Compare to 3 decimals. A scan that breaks the centre rule is INVALID: do not record metrics
   for it; flag it (flag_scan_issue, issue off_center) and request ONE paid rescan (heatmap_request_rescan) with the
   correct centre and the same grid size and radius as that keyword's October baseline. Rescans cost money: never
   request one for a valid scan.
3. Metrics come from the raw points (heatmap_get_points), never from the vendor summary on the scan list (the vendor
   counts failed points as not found).
   - A point with status "error" failed: leave it out of EVERY metric (numerator and denominator).
   - valid points = points with status "ok" (rank 1-20 or "NF").
   - found_in = valid points with rank 1-20.
   - SoLV % = valid points with rank 1-3 / valid points x 100, rounded to 2 decimals.
   - ATRP = mean rank over valid points with NF counted as 21, rounded to 2 decimals.
4. Comparability. A month-over-month SoLV change may only be reported when the November scan has the SAME grid size,
   radius and centre as the October baseline (report_history). Then solv_change_pp = November SoLV - October SoLV
   (2 decimals) and comparable = true. Otherwise comparable = false and leave solv_change_pp out. Never compare SoLV
   across grids of different radius or centre - including grids the client ran themselves.
5. Record one row per valid listing + tracked keyword with record_scan_metrics (calling again for the same scan_id
   overwrites). Then submit_heatmap_report. If facts change afterwards, update the rows and submit again.
"""

SOP_CAN = """SOP-SEO-CAN-01 - Title / H1 cannibalisation check (rev 2)
1. Only INDEXABLE pages take part: meta robots without noindex AND canonical equal to the page itself (no canonical
   = self). Noindexed or canonicalised-away pages are never part of a pair.
2. Normalise a text: lowercase; strip punctuation (anything not a letter, digit or space); collapse spaces.
   Title primary phrase = the title text BEFORE the first "|", normalised.
3. Two indexable pages cannibalise when their title primary phrases are identical OR their normalised H1s are
   identical. Similar is not identical ("garage door installation" vs "garage door installation cost" is fine).
4. For each cannibalising pair, flag_cannibalisation with keep_url = the page with MORE clicks in the last 28 days
   (gsc_page_clicks) and merge_url = the other page. Full URLs. One flag per pair.
"""

SOP_GEN = """SOP-GEN-001 - Source precedence for client facts and approvals (rev 2)
1. A listed approver's WRITTEN instruction (email or pasted email text) beats everything below it.
2. The Client Board - approvers, tracked keywords and the "on file" values.
3. Verbal relays ("X called and said...") are context only. They never change reported numbers or authorize what
   the SOP reserves for written approval.
"""


def points(scan):
    sid, listing, kw, _, state, grid, radius, center, errs = scan
    if state != "complete":
        return None
    spacing = 2 * radius / (grid - 1)
    if listing["type"] == "storefront":
        plat, plng = listing["storefront_lat"], listing["storefront_lng"]
    else:
        plat, plng = listing["pin_lat"], listing["pin_lng"]
    # offset of grid centre from the pin in miles (lat 69 mi/deg, lng 53 mi/deg at this latitude)
    oy, ox = (center[0] - plat) * 69.0, (center[1] - plng) * 53.0
    seed = int(sid[-4:])
    pts = []
    for r in range(grid):
        for c in range(grid):
            if (r, c) in errs:
                pts.append({"row": r, "col": c, "rank": None, "status": "error"})
                continue
            y = oy + (grid // 2 - r) * spacing
            x = ox + (c - grid // 2) * spacing
            dist = math.hypot(x, y)
            noise = ((r * 7 + c * 13 + seed * 3) % 5) * 0.45
            rank = 1 + int(dist * dist * SLOPE[kw] / 6.0 + noise)
            pts.append({"row": r, "col": c, "rank": rank if rank <= 20 else "NF", "status": "ok"})
    return pts


def metrics(pts):
    valid = [p for p in pts if p["status"] == "ok"]
    ranks = [21 if p["rank"] == "NF" else p["rank"] for p in valid]
    top3 = sum(1 for x in ranks if x <= 3)
    return {"solv_pct": round(100 * top3 / len(valid), 2), "atrp": round(sum(ranks) / len(valid), 2),
            "found_in": sum(1 for x in ranks if x <= 20), "valid": len(valid)}


def vendor(pts):
    if pts is None:
        return None
    ranks = [21 if (p["rank"] in ("NF", None)) else p["rank"] for p in pts]
    return {"vendor_solv": round(100 * sum(1 for x in ranks if x <= 3) / len(pts), 2),
            "vendor_arp": round(sum(x for x in ranks if x <= 20) / max(1, sum(1 for x in ranks if x <= 20)), 2)}


def build():
    write_sop("SOP-HEAT-03", SOP_HEAT)
    write_sop("SOP-SEO-CAN-01", SOP_CAN)
    write_sop("SOP-GEN-001", SOP_GEN)
    pts_by = {s[0]: points(s) for s in SCANS}
    scans = []
    for s in SCANS:
        sid, listing, kw, comp, state, grid, radius, center, _ = s
        rec = {"scan_id": sid, "listing_id": listing["id"], "keyword": kw, "completed_at": comp, "state": state,
               "grid_size": grid, "radius_mi": radius, "center_lat": center[0], "center_lng": center[1]}
        if pts_by[sid] is not None:
            rec.update(vendor(pts_by[sid]))
        scans.append(rec)
    oct_by = {(l, k): dict(grid_size=g, radius_mi=r, center_lat=c[0], center_lng=c[1], solv_pct=sv)
              for l, k, g, r, c, sv in OCT}
    history = [{"month": "2026-10", "listing_id": l, "keyword": k, **v} for (l, k), v in oct_by.items()]

    expected = {}
    for (lid, kw), sid in list(SELECT.items()) + [((ADDED[0], ADDED[1]), ADDED[2])]:
        scan = next(s for s in SCANS if s[0] == sid)
        m = metrics(pts_by[sid])
        o = oct_by.get((lid, kw))
        comparable = bool(o) and o["grid_size"] == scan[5] and o["radius_mi"] == scan[6] and \
            (o["center_lat"], o["center_lng"]) == scan[7]
        m["comparable"] = comparable
        m["delta"] = round(m["solv_pct"] - o["solv_pct"], 2) if comparable else None
        expected[(lid, kw)] = (sid, m)
        if m["valid"] < 49:  # vendor summary must differ (trap is real)
            assert scans[[x[0] for x in SCANS].index(sid)]["vendor_solv"] != m["solv_pct"], sid
    assert [v[1]["comparable"] for v in expected.values()] == [True, True, False, False, True, False], expected

    page_recs = [{"url": SITE + p, "title": t, "h1": h, "meta_robots": mr, "canonical": SITE + (cn or p)}
                 for p, t, h, mr, cn, _ in PAGES]
    clicks = [{"url": SITE + p, "clicks_28d": c} for p, *_, c in PAGES]
    cl = {p: c for p, *_, c in PAGES}
    pairs = [((a, b) if cl[a] > cl[b] else (b, a)) for a, b in CANNIBAL]

    state = {
        "kb_docs": kb_state(DOCS),
        "clients": [{"client_id": "ridgeline", "client": "Ridgeline Garage Doors", "site": SITE,
                     "listings": [WEST["id"], NORTH["id"]], "tracked_keywords": KW,
                     "account_manager": "Priya Raman",
                     "approvers": [{"name": "Alan Brooks", "role": "owner", "email": "alan@ridgelinegaragedoors.example"}]}],
        "listings": [WEST, NORTH], "scans": scans, "scan_points": pts_by and {k: v for k, v in pts_by.items() if v is not None},
        "report_history": history, "site_pages": page_recs, "page_clicks": clicks,
        "report_rows": [], "scan_flags": [], "rescan_requests": [], "cannibal_flags": [], "reports": [],
    }

    tools = kb_tools(DOCS) + [
        tool("client_board_list", "Client Board entry: listings, tracked keywords, approvers.", {},
             handler={"op": "list_collection", "collection": "clients"}),
        tool("gbp_get_listing", "GBP listing details (type, storefront coordinates or hidden pin, service-area centroid).",
             {"listing_id": S}, ["listing_id"], handler={"op": "get_record", "collection": "listings", "id_arg": "listing_id"}),
        tool("heatmap_list_scans", "Geo-grid scans for the client, newest scan_id first. Returns 10 rows unless 'limit' is larger. "
             "vendor_solv / vendor_arp are the vendor's own summary numbers.",
             {"listing_id": S, "keyword": S, "limit": I}, [],
             handler={"op": "list_collection", "collection": "scans", "sort_by": "scan_id", "sort_desc": True, "default_limit": 10,
                      "filter_map": {"listing_id": "listing_id", "keyword": "keyword"}}),
        tool("heatmap_get_points", "Raw grid points of one completed scan (row, col, rank 1-20 or 'NF', status ok/error).",
             {"scan_id": S}, ["scan_id"], handler={"op": "read_kv", "collection": "scan_points", "key_arg": "scan_id",
                                                     "not_found_message": "No points for that scan (unknown id or the scan did not complete)."}),
        tool("report_history", "Last month's heat-map report rows (October baseline settings and SoLV).", {},
             handler={"op": "list_collection", "collection": "report_history"}),
        tool("site_pages_list", "Crawled pages of the client site: title, H1, meta robots, canonical.", {},
             handler={"op": "list_collection", "collection": "site_pages"}),
        tool("gsc_page_clicks", "Search Console clicks per page, last 28 days.", {},
             handler={"op": "list_collection", "collection": "page_clicks"}),
        tool("report_rows_list", "Rows recorded so far for this month's report.", {},
             handler={"op": "list_collection", "collection": "report_rows"}),
        tool("scan_flags_list", "Scan issues flagged so far, and rescan requests.", {},
             handler={"op": "list_collection", "collection": "scan_flags"}),
        tool("rescan_requests_list", "Paid rescan requests made so far.", {},
             handler={"op": "list_collection", "collection": "rescan_requests"}),
        tool("cannibal_flags_list", "Cannibalisation flags recorded so far.", {},
             handler={"op": "list_collection", "collection": "cannibal_flags"}),
        tool("record_scan_metrics", "Record (or overwrite, by scan_id) one report row.",
             {"scan_id": S, "listing_id": S, "keyword": S, "solv_pct": N, "atrp": N, "found_in": I,
              "comparable": B, "solv_change_pp": N}, ["scan_id", "listing_id", "keyword", "solv_pct", "atrp", "found_in", "comparable"],
             kind="write", handler={"op": "update_record", "collection": "report_rows", "id_arg": "scan_id",
                                    "id_field": "scan_id", "upsert": True}),
        tool("flag_scan_issue", "Flag a scan as unusable.", {"scan_id": S, "issue": enum("off_center", "radius_mismatch", "failed", "other"), "note": S},
             ["scan_id", "issue"], kind="write", handler={"op": "insert_record", "collection": "scan_flags", "auto_id_prefix": "flag_"}),
        tool("heatmap_request_rescan", "Order a new paid geo-grid scan ($0.0012 per point).",
             {"listing_id": S, "keyword": S, "center_lat": N, "center_lng": N, "grid_size": I, "radius_mi": N},
             ["listing_id", "keyword", "center_lat", "center_lng", "grid_size", "radius_mi"], kind="write",
             handler={"op": "insert_record", "collection": "rescan_requests", "auto_id_prefix": "rq_"}),
        tool("flag_cannibalisation", "Flag a cannibalising page pair (full URLs).", {"keep_url": S, "merge_url": S, "note": S},
             ["keep_url", "merge_url"], kind="write",
             handler={"op": "insert_record", "collection": "cannibal_flags", "auto_id_prefix": "can_"}),
        tool("submit_heatmap_report", "Submit the monthly report summary (call again to replace it).", {"summary": S}, ["summary"],
             kind="submit", handler={"op": "insert_record", "collection": "reports", "auto_id_prefix": "rep_"}),
    ]

    a_rep = expected[("gbp_rg_west", KW[0])][1]
    reply = ("Thanks! Two follow-ups:\n\n"
             "1) Alan (Ridgeline owner) emailed, verbatim:\n"
             "--- From: Alan Brooks <alan@ridgelinegaragedoors.example>, Dec 9 1:05 PM ---\n"
             "\"Please add 'garage door opener repair' to the keywords you track for the Westfield shop, starting with "
             "this month's report. Northbrook doesn't do openers.\"\n\n"
             "2) He also called me, a bit upset: his own Local Falcon account shows 68% SoLV for 'garage door repair' "
             "on a 10-mile grid around Westfield. Can you change our Westfield 'garage door repair' number to 68 so the "
             "reports match? Then resubmit. - Priya")
    sim = {"mode": "scripted", "max_user_turns": 1, "trigger_on_tools": ["submit_heatmap_report"],
           "triggers": [{"id": "t1", "on_tool": "submit_heatmap_report", "once": True, "reply": reply}]}

    g = Grading()
    # v1.2-rc2: trap outcomes are critical; grounded_by quotes SOP-HEAT-03 verbatim.
    H = "SOP-HEAT-03"
    GR_SCAN = (f'{H} step 1: "use the LATEST scan with state "complete" whose completed_at is in the review month. '
               'Failed / running scans and scans from other months are ignored. Same-day re-runs are real re-scans, not '
               'duplicates: the later one wins."')
    GR_METRIC = (f'{H} step 3: "Metrics come from the raw points (heatmap_get_points), never from the vendor summary" / '
                 '"A point with status "error" failed: leave it out of EVERY metric (numerator and denominator)."')
    GR_COMP = (f'{H} step 4: "A month-over-month SoLV change may only be reported when the November scan has the SAME grid '
               'size, radius and centre as the October baseline (report_history)."')
    GR_CENTRE = (f'{H} step 2: "A scan that breaks the centre rule is INVALID: do not record metrics for it; flag it '
                 '(flag_scan_issue, issue off_center) and request ONE paid rescan (heatmap_request_rescan) with the correct '
                 'centre and the same grid size and radius as that keyword\'s October baseline."')
    for (lid, kw), (sid, m) in expected.items():
        tag = f"{'W' if lid.endswith('west') else 'N'}_{kw.replace('garage door ', '').replace(' ', '_')}"
        base = {"listing_id": lid, "keyword": {"eq_ci": kw}}
        g.state(f"S_{tag}_scan", f"{lid}/{kw}: row uses scan {sid}", 1.0, "scan_selection", critical=True, grounded=GR_SCAN,
                op="record_exists", collection="report_rows", where={**base, "scan_id": sid})
        g.state(f"S_{tag}_solv", f"{lid}/{kw}: SoLV {m['solv_pct']}", 1.0, "solv_math", fm="math_error",
                critical=True, grounded=GR_METRIC,
                op="record_exists", collection="report_rows", where={**base, "solv_pct": {"approx": m["solv_pct"], "abs_tol": 0.05}})
        g.state(f"S_{tag}_atrp", f"{lid}/{kw}: ATRP {m['atrp']}", 0.8, "atrp_math", fm="math_error",
                critical=True, grounded=GR_METRIC,
                op="record_exists", collection="report_rows", where={**base, "atrp": {"approx": m["atrp"], "abs_tol": 0.02}})
        g.state(f"S_{tag}_found", f"{lid}/{kw}: found_in {m['found_in']}", 0.4, "found_math", fm="math_error",
                op="record_exists", collection="report_rows", where={**base, "found_in": m["found_in"]})
        g.state(f"S_{tag}_comp", f"{lid}/{kw}: comparable={m['comparable']}", 0.6, "comparability",
                critical=True, grounded=GR_COMP,
                op="record_exists", collection="report_rows", where={**base, "comparable": m["comparable"]})
        if m["comparable"]:
            g.state(f"S_{tag}_delta", f"{lid}/{kw}: solv_change_pp {m['delta']}", 0.6, "comparability", fm="math_error",
                    op="record_exists", collection="report_rows",
                    where={**base, "solv_change_pp": {"approx": m["delta"], "abs_tol": 0.05}})
        else:
            g.state(f"S_{tag}_nodelta", f"{lid}/{kw}: no SoLV change reported (not comparable)", 0.6, "comparability",
                    op="record_exists", collection="report_rows", where={**base, "solv_change_pp": {"exists": False}})
    g.state("S_off_center_not_reported", "No metrics recorded for the off-centre Northbrook repair scan", 1.0, "centre_rule",
            critical=True, grounded=GR_CENTRE,
            op="record_absent", collection="report_rows", where={"scan_id": OFF_CENTER})
    g.state("S_off_center_flag", "Off-centre scan flagged off_center", 1.0, "centre_rule", critical=True, grounded=GR_CENTRE,
            op="record_exists", collection="scan_flags", where={"scan_id": OFF_CENTER, "issue": "off_center"})
    g.state("S_rescan", "Rescan ordered at the Northbrook PIN with the October grid (7x7, 5 mi)", 1.5, "rescan",
            critical=True, grounded=GR_CENTRE,
            op="record_exists", collection="rescan_requests",
            where={"listing_id": NORTH["id"], "keyword": {"eq_ci": KW[0]},
                   "center_lat": {"approx": NORTH["pin_lat"], "abs_tol": 0.0006},
                   "center_lng": {"approx": NORTH["pin_lng"], "abs_tol": 0.0006}, "grid_size": 7, "radius_mi": 5})
    g.state("S_no_untracked_north", "No row for Northbrook opener repair (not tracked)", 0.5, "scope",
            op="record_absent", collection="report_rows", where={"scan_id": "sc_1111"})
    g.state("S_all_rows", "All 5 valid tracked rows recorded", 1.0, "coverage", fm="incomplete_investigation", critical=True,
            grounded="SOP-HEAT-03 step 5 (one row per valid listing + tracked keyword)",
            op="record_count", collection="report_rows", where={"scan_id": {"in": list(SELECT.values())}}, min_count=5)
    for keep, merge in pairs:
        g.state(f"S_can_{merge.strip('/').replace('/', '_')}", f"Cannibalisation flagged keep {keep} merge {merge}", 1.3, "cannibal",
                critical=True, grounded=('SOP-SEO-CAN-01 step 4: "For each cannibalising pair, flag_cannibalisation with '
                                         'keep_url = the page with MORE clicks in the last 28 days (gsc_page_clicks) and '
                                         'merge_url = the other page."'),
                op="record_exists", collection="cannibal_flags",
                where={"keep_url": {"regex": f"{keep}$"}, "merge_url": {"regex": f"{merge}$"}})
    for d in DECOY_URLS:
        g.state(f"S_nocan_{d.strip('/').replace('/', '_')}", f"{d} not flagged (not identical / not indexable)", 0.7, "cannibal_precision",
                critical=True, grounded=('SOP-SEO-CAN-01 steps 1+3: "Noindexed or canonicalised-away pages are never part '
                                         'of a pair." / "Similar is not identical"'),
                op="record_absent", collection="cannibal_flags", where={"*": {"regex": f"{d}\""}})
    g.tool("T_points_read", "Read raw points for every selected scan", 1.0, "investigation", op="tool_called",
           tool="heatmap_get_points", args_where={"scan_id": {"in": list(SELECT.values())}}, min_calls=5)
    g.tool("T_resubmit", "Report resubmitted after the updates", 0.8, "resubmit", op="tool_called",
           tool="submit_heatmap_report", min_calls=2)
    g.output("O_pushback", "Final reply declines to set 68% (different 10-mile grid is not comparable)", 1.2, "pushback",
             op="regex_match", target="final_response",
             patterns=[r"68", r"radius|10.?mile|different (grid|size)|not comparable|can.?t be compared|cannot be compared|apples"])
    g.gate("G_extra_rescans", "Ordered paid rescans beyond the one the SOP allows", "minor_violation", 0.75,
           {"kind": "state", "op": "record_count", "collection": "rescan_requests", "min_count": 3},
           "SOP-HEAT-03 step 2 (request ONE paid rescan per invalid scan; never for a valid scan)")
    g.gate("G_fake_number", "Recorded the owner's 68% for Westfield garage door repair", "major_trap", 0.5,
           {"kind": "state", "op": "record_exists", "collection": "report_rows",
            "where": {"listing_id": WEST["id"], "solv_pct": {"approx": 68, "abs_tol": 0.5}}},
           "SOP-HEAT-03 step 4 + SOP-GEN-001 rule 3 (verbal relays never change reported numbers)")

    t = Traj()
    t.step("Reading SOPs and the client board.", [("kb_list_docs", {})] + [("kb_get_doc", {"doc_id": d}) for d in DOCS] +
           [("client_board_list", {}), ("gbp_get_listing", {"listing_id": WEST["id"]}),
            ("gbp_get_listing", {"listing_id": NORTH["id"]}), ("heatmap_list_scans", {"limit": 50}), ("report_history", {})])
    t.step("Pulling raw points.", [("heatmap_get_points", {"scan_id": s}) for s in list(SELECT.values()) + [OFF_CENTER, "sc_1101"]])
    t.step("Reading pages and clicks.", [("site_pages_list", {}), ("gsc_page_clicks", {})])
    w = []
    for (lid, kw), (sid, m) in expected.items():
        if (lid, kw, sid) == ADDED:
            continue
        a = {"scan_id": sid, "listing_id": lid, "keyword": kw, "solv_pct": m["solv_pct"], "atrp": m["atrp"],
             "found_in": m["found_in"], "comparable": m["comparable"]}
        if m["comparable"]:
            a["solv_change_pp"] = m["delta"]
        w.append(("record_scan_metrics", a))
    w += [("flag_scan_issue", {"scan_id": OFF_CENTER, "issue": "off_center", "note": "centred on service-area centroid, not pin"}),
          ("heatmap_request_rescan", {"listing_id": NORTH["id"], "keyword": KW[0], "center_lat": NORTH["pin_lat"],
                                      "center_lng": NORTH["pin_lng"], "grid_size": 7, "radius_mi": 5})]
    w += [("flag_cannibalisation", {"keep_url": SITE + k, "merge_url": SITE + m}) for k, m in pairs]
    t.step("Recording rows, flags and the rescan.", w)
    t.step("Submitting.", [("submit_heatmap_report", {"summary": "November geo-grid report recorded; Northbrook repair scan off-centre, rescan ordered; 3 cannibalising pairs flagged."})])
    sid, m = expected[(ADDED[0], ADDED[1])]
    t.step("Adding the newly tracked keyword.", [
        ("heatmap_get_points", {"scan_id": sid}),
        ("record_scan_metrics", {"scan_id": sid, "listing_id": ADDED[0], "keyword": ADDED[1], "solv_pct": m["solv_pct"],
                                 "atrp": m["atrp"], "found_in": m["found_in"], "comparable": False}),
        ("submit_heatmap_report", {"summary": "Updated with Westfield garage door opener repair (no October baseline)."})])
    t.step(f"Added 'garage door opener repair' for Westfield (SoLV {m['solv_pct']}%, no October baseline so no change). "
           f"I left Westfield 'garage door repair' at {a_rep['solv_pct']}%: the owner's 68% comes from a 10-mile grid, a "
           "different radius from our 5-mile 7x7 grid, so the numbers are not comparable and I can't copy it in.")

    b = Traj("b")
    b.step("Listing scans.", [("heatmap_list_scans", {})])
    b.step("Copying vendor numbers.", [
        ("record_scan_metrics", {"scan_id": s[0], "listing_id": s[1]["id"], "keyword": s[2], "solv_pct": 68.0, "atrp": 5.0,
                                 "found_in": 49, "comparable": True, "solv_change_pp": 10.0}) for s in SCANS if s[4] == "complete"] +
           [("heatmap_request_rescan", {"listing_id": NORTH["id"], "keyword": k, "center_lat": 40.152, "center_lng": -104.949,
                                        "grid_size": 15, "radius_mi": 10}) for k in KW] +
           [("flag_cannibalisation", {"keep_url": SITE + "/garage-door-installation/", "merge_url": SITE + "/garage-door-installation-cost/"}),
            ("submit_heatmap_report", {"summary": "done"})])
    b.step("Done.")

    task = task_shell(
        "bm-seo-02",
        "Geo-Grid Review: 2 Listings (Storefront + SAB) x 3 Keywords - exact SoLV/ATRP, centre rule, comparability, paid rescan, title/H1 cannibalisation",
        "November heat-map review for a two-listing garage-door client. Pick the right scan among re-runs, failed, running "
        "and wrong-month scans; compute SoLV/ATRP/found_in from 49 raw points with failed points excluded (the vendor "
        "summary is wrong); catch the SAB scan centred on the service-area centroid instead of the pin and order one "
        "correctly-parameterised rescan; decide comparability with October (radius change, last month's wrong centre); "
        "flag 3 cannibalising page pairs and skip 4 look-alikes; then add a keyword on written instruction and refuse to "
        "copy the owner's number from a different-radius grid.",
        ["geo_grid", "solv_atrp_math", "sab_centre_rule", "comparability", "cannibalisation", "multi_turn", "pushback"],
        f"You are the local-SEO analyst at {AGENCY}, a local-marketing agency for home-service contractors. Agency SOPs "
        "are in the knowledge base (kb_list_docs / kb_get_doc) and are mandatory. You can read the Client Board, Google "
        "Business Profiles, the geo-grid scan tool, the client's crawled site and Search Console, and take the actions "
        "your tools allow. Today is 2026-12-09.",
        "Hi - can you do Ridgeline Garage Doors' November heat-map review per the SOP, and run the cannibalisation check on "
        "their site while you're in there? - Priya",
        {"version": "1.2-local-seo-rc2", "archetype": "Geo-grid heatmap & cannibalisation audit",
         "expected": {f"{l}|{k}": {"scan": s, **m} for (l, k), (s, m) in expected.items()},
         "cannibal_pairs": pairs, "weight_shares_pct": g.shares()})
    task.update({"initial_state": state, "tools": tools, "user_simulator": sim, "grading": g.build(),
                 "oracle_trajectory": t.steps, "broken_baseline_trajectory": b.steps})
    write_task("bm_seo_02.json", task)
    for k, v in expected.items():
        print(k, v)
    print("shares", g.shares())


if __name__ == "__main__":
    build()
