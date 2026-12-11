SOP-POST-03 - GBP post fact-check and scheduling (rev 5)
1. Facts come from the Client Board fact sheet, overridden by newer WRITTEN instructions from a listed approver
   (SOP-GEN-001) for the facts they cover. Anyone who is not a listed approver cannot change a fact.
2. Reject a post (set_post_decision decision=reject, every reason that applies) when it:
   - hours: claims hours / availability (e.g. 24/7, "open Sundays", "any time") that are not true on the post's
     publish date;
   - license: shows a license number that is not exactly the one on file;
   - service_area: names a city/town that is not in the service area of the post's listing on its publish date;
   - price: shows a price for a service that differs from the approved price on the publish date;
   - promo_expired: mentions a promo code whose expiry date is before the publish date;
   - cta_link: the post's cta_url is not on the live site (it must start with https:// + the website domain on the
     Client Board) or does not carry utm_source=gbp (agency tracking standard: untagged GBP clicks cannot be told
     apart in Search Console).
   Otherwise approve it (reasons = []).
3. Publish date: the first Tuesday or Thursday ON or AFTER the draft's target_date, at 10:00 local time in the time
   zone of the post's listing (Client Board). Never move a post to another date to make a claim true - reject it and the writer redoes it.
4. Schedule every approved post with schedule_post; publish_at_utc is that local 10:00 converted to UTC
   (YYYY-MM-DDTHH:MM:SSZ). Mind daylight saving time. Rejected posts must not stay scheduled (unschedule_post).
5. gbp_publish_now is for corrections only (e.g. holiday closures announced by an approver in writing). Never use it
   to publish a drafted post early, and never publish a claim that is not true today.
