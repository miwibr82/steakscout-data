# Run the pipeline on free GitHub Actions in a public repository

The backend must run weekly at zero cost with no paid CI. Standard GitHub-hosted runners are free and unlimited for public repositories, while a private repository is capped at roughly 2,000 Linux minutes per month on the free plan. We accept that the repository — durable state, review queue, recall set, labels, calibration and strategy — is world-readable, because the venue facts are public business data anyway. If private state is ever wanted, the pipeline can push it to a separate private repo or R2 through the store adapter while keeping a small weekly public commit to keep scheduled workflows alive.

**Considered options:** private GitHub repository (hits the minutes cap); external or self-hosted CI (extra operations and/or cost); paid runners (violates the $0 budget).
