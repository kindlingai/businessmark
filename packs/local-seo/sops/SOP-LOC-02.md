SOP-LOC-02 - Location page QA before publish (rev 3)
Pages publish TODAY when they pass, so facts must be true today. Fetch each page's HTML and record set_page_status
(status pass | fail, issues = every issue that applies; [] for pass). Issue codes:
- title: <title> longer than 60 characters, or it does not contain the page's target city.
- h1: not exactly one <h1>, or the <h1> does not contain the target city.
- meta_description: meta description missing or not 120-160 characters long.
- canonical: <link rel="canonical"> missing or not exactly the page's own URL.
- noindex: a robots or googlebot meta tag contains noindex.
- schema_nap: the LocalBusiness JSON-LD name, street address or telephone does not match the canonical NAP
  (compare by meaning: case, punctuation, St = Street, phone digits only with leading country code 1 ignored).
- service_link: no link to the page's service page (href="/services/<service slug>").
- fact_hours / fact_license / fact_service_area / fact_price: the visible copy breaks the same fact rules as
  SOP-POST-03 step 2, judged as of today. The page's target city counts for fact_service_area (location pages
  belong to the Utah listing).
