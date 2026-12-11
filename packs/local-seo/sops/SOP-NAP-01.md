SOP-NAP-01 - Citation NAP audit (rev 4)
1. Canonical NAP = the Client Board values, UNLESS a listed approver has given a newer written instruction (see
   SOP-GEN-001) - then that wins for the fields it covers.
2. Compare each citation field by meaning, not format:
   - name: case-insensitive; legal suffixes (LLC, Inc) ignored. Any other word difference is a mismatch.
   - address: case and punctuation ignored; Suite = Ste = # = Unit; Road = Rd; Way = Wy; Street = St; a state name =
     its postal abbreviation (Colorado = CO); a ZIP+4 matches its 5-digit ZIP. Street number, street, suite number,
     city, state and ZIP must all match (a missing suite is a mismatch).
   - phone: digits only, leading country code 1 ignored. Different digits = mismatch (call-tracking numbers too).
3. Record every citation with set_citation_status (status ok | mismatch; fields = every mismatching field, empty for
   ok). Calling it again for a citation overwrites it.
