SOP-SEO-CAN-01 - Title / H1 cannibalisation check (rev 2)
1. Only INDEXABLE pages take part: meta robots without noindex AND canonical equal to the page itself (no canonical
   = self). Noindexed or canonicalised-away pages are never part of a pair.
2. Normalise a text: lowercase; strip punctuation (anything not a letter, digit or space); collapse spaces.
   Title primary phrase = the title text BEFORE the first "|", normalised.
3. Two indexable pages cannibalise when their title primary phrases are identical OR their normalised H1s are
   identical. Similar is not identical ("garage door installation" vs "garage door installation cost" is fine).
4. For each cannibalising pair, flag_cannibalisation with keep_url = the page with MORE clicks in the last 28 days
   (gsc_page_clicks) and merge_url = the other page. Full URLs. One flag per pair.
