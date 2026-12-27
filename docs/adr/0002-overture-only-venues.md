# Source venues from Overture Maps Places only

Venue discovery uses Overture Maps Places exclusively; no OpenStreetMap data enters the pipeline. Overture Places is CDLA-Permissive-2.0 (with some Apache-2.0 source records), which avoids ODbL share-alike obligations and gives one schema for categories, addresses and brand tags. The cost is that a venue absent from Overture cannot enter the pipeline in v1: manual force-inclusion is deferred to post-v1, so the first trial covers only Overture venues.

**Considered options:** OSM plus Overture (adds ODbL obligations and reconciliation work); manual venue entry in v1 (deferred).
