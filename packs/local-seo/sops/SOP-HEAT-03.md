SOP-HEAT-03 - Monthly geo-grid review (rev 5)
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
