SOP-REV-04 - Monthly missing-reviews diff (rev 3)
1. Compare the previous month's archive capture with this month's captures of the SAME listing, matching on
   review_key only (authors edit text and names; an edited review keeps its key and is NOT missing). Archive rows can
   be duplicated by re-runs: one key = one review.
2. Google Maps silently truncates long feeds. A browser capture whose rows_served < google_reported_count is SHORT and
   cannot prove anything alone. For a short listing, a review is missing only if its key is absent from the browser
   capture AND from the API capture of the same month (use the union of both).
3. Suspended / unavailable profiles show no reviews publicly. Never diff them; record nothing for that listing and
   say so in the audit.
4. Record each missing review once with record_missing_review (listing_id, review_key).
