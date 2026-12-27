# Steak Scout Data

The backend that discovers, verifies and publishes Australian venues that serve steak, including venues running recurring weekday steak-night specials.

## Language

**Venue**:
A physical Australian business that serves or may serve steak, tracked under a permanent internal identifier.
_Avoid_: Place, listing, record

**Candidate**:
An Overture place row under consideration during discovery, before it is either tracked as a **Venue** or excluded.

**Special**:
A recurring, weekday-anchored offer in which a steak meal is the subject; its identity is syntactic and follows the merge rule in SPEC §7.1.2.
_Avoid_: Offer, deal, promotion

**Steak item**:
A menu item containing a valid beef steak cut after species and non-steak-form exclusions.
_Avoid_: Steak dish, menu item (generic)

**Evidence status**:
What the pipeline found for a **Venue**: `unknown`, `no_steak`, `steak_general`, `steak_night`, `blocked`, or `error`.

**Steak night**:
The **Evidence status** `steak_night`: the venue has at least one valid **Special**.

**Steak general**:
The **Evidence status** `steak_general`: the venue has at least one valid **Steak item** on a menu, with no recurring weekday **Special**.

**Publication state**:
What the app may see for a **Venue**: `draft`, `in_review`, `published`, `unpublished`, `excluded`, or `closed`. Only `published` venues appear in the **Published snapshot**.
_Avoid_: Status, visibility

**Offer confidence**:
An auditable score for how likely the published steak evidence is valid; once calibrated it reads as a probability of valid. Exposed in the **Published snapshot** as `confidence`.
_Avoid_: Confidence, venue confidence

**Venue confidence**:
An internal score for how likely a **Venue**'s identity and location are correct. Never published.
_Avoid_: Confidence

**Tier**:
A **Venue**'s re-check cadence class (T0–T5, plus blocked/error) derived from evidence strength and crawl outcome.

**Crawl result**:
The outcome of a venue visit: `found`, `complete`, `truncated`, `blocked`, or `error`. A `truncated` visit never implies absence of steak.

**Blocked**:
The site or its robots.txt refused access; an access-policy outcome that is never bypassed.

**Error**:
Access was allowed but fetching or extraction failed; a transient or broken source.

**Review reason**:
A canonical reason a **Venue** requires human review, shared by the publication gate and the review queue.

**Exclusion reason**:
The canonical reason a **Candidate** is excluded from crawling and publication (such as brand, category, `no_website`, duplicate, closed, or `name_no_signal`).

**Session**:
The optional meal window of a **Special**: `lunch`, `dinner`, or `all_day`.

**Cut**:
The closed enum of beef steak cuts extracted from a **Steak item**: `scotch_fillet`, `eye_fillet`, `porterhouse`, `t_bone`, `rump`, `sirloin`, or `other`.

**Durable state**:
The committed, versioned record of what the pipeline knows about every **Venue** and its history; authoritative across runs.
_Avoid_: Database, cache

**Published snapshot**:
The gzipped static dataset the app downloads and verifies through the manifest.
_Avoid_: API, feed

**Recall set**:
The curated list of **Venues** expected to be found; every miss must be explained in the recall report.

**Fingerprint**:
A normalised identity key (name, suburb, postcode) used to re-link a **Venue** when its Overture ID changes or disappears.
