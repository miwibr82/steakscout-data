# Distribute a static gzipped snapshot with client-side queries

The backend has no runtime API: a weekly pipeline publishes a manifest plus a gzipped national venues snapshot (and generated per-state shards) as static files on Cloudflare Pages, and the Android app downloads the snapshot into a local Room database and answers all search, filter and map queries on-device. This keeps hosting and egress free, keeps every published claim auditable as a file, and avoids running a server. Only gzipped venue data is stored because Pages caps files at 25 MiB on disk; publishing sits behind a store adapter so a later move to R2 plus a custom domain stays isolated to that adapter.

**Considered options:** a runtime search API (server cost and operations); uncompressed files on Pages (exceed the per-file cap at national scale); R2 plus custom domain now (deferred as a migration path).
