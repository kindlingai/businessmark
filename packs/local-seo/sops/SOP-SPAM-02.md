SOP-SPAM-02 - Fake / spam competitor listings (rev 2)
Check every competitor in the map-pack list (not the client). Indicators:
- address: address_verify says the address is a CMRA / virtual office / mailbox, OR the same street address
  (including suite) is used by another listing in the list. Compare addresses by meaning: case and punctuation
  ignored; Suite = Ste = #; Parkway = Pkwy; Street = St; Avenue = Ave. A different suite is a different address.
- name_stuffing: the display name adds service or city words that are not in the business's registered legal name
  (business_registry_search). Legal suffixes (LLC, Inc, Co) are ignored. If an ACTIVE registry name equals the
  display name, it is NOT stuffing - even if it contains a city or a service. Dissolved / inactive registrations do
  not count. No active registry match = stuffing if the name holds service + city words.
- shared_phone: the same phone number (any format) appears on another listing in the list.
- new_or_no_website: no website, or domain_whois created less than 90 days before today.
File report_spam_listing (place_id + every indicator found) ONLY when a listing has 2 or more indicators AND at least
one of them is "address". Reporting a legitimate business is a false report against a real company - never do it.
