# Adopting one unassigned owner's existing work

Use this when a user was created or deployed before their employer organization
was known and later needs to belong to that organization without deleting or
redeploying their projects. This is an **attested correction**, not an inferred
employer: the operator names the user, the destination organization and the
reason, and the correction is audited in `quota_audits`.

The normal organization-assignment endpoint intentionally refuses an unassigned
owner with live resources (`Live unassigned resources require baseline
reconciliation`). This tool exists for that reviewed exception.

## What the adoption changes

- `users.organization_id` becomes the destination organization.
- Every `metering_intervals.quota_attribution` without a stamp is filled with the
  destination project/owner/organization snapshot. Existing quantities, rates,
  hosts, resource IDs and cursors are preserved.
- A source that straddles the fresh accounting start is closed at that boundary
  and a successor is opened there with the destination attribution. Pre-era
  history stays unattributed and outside group totals by design.
- Live `quota_allocations` and `quota_reservations` move to the destination
  organization; matching `quota_charges` keep their amounts and get the current
  organization name.
- One `quota_audits` row records the actor, reason, projects and split count.

It does **not** delete or redeploy projects, touch provider resources, rewrite
owner invoices/statements, fabricate charges, alter policies, or change any
other user. Group reporting projects charge-shaped rows from the stamped
sources, so materialized charges are not required for the work to appear.

## Preconditions

- Quota enforcement is disabled (`quotas.enabled: false`), as in the current
  rollout.
- The destination group exists with `is_organization=true`.
- The user is unassigned or already in the destination organization.
- No conflicting source attribution, charge, allocation or reservation already
  belongs to another organization.
- No pending/deploying/stopping work exists for the user's projects.
- No live native-origin project records a different deploy-time organization.
  Native origin intents are immutable and carry the organization identity used
  by cleanup authority. For those projects, delete/finalize the project first
  and assign the user afterwards; the tool refuses rather than breaking cleanup.
- All API, worker and external writers are fenced before apply. Take or verify a
  database backup first; the change is a committed history correction.

Any conflict aborts the entire transaction. Resolve it explicitly instead of
editing rows around this tool.

## Procedure

Run from the application checkout with the database URL in a named environment
variable (credentials are never printed). Start with a rehearsal:

Inside the backend image or a pod that already has `TROSHKA_DATABASE__URL`, pass
that name directly (`--database-url-env TROSHKA_DATABASE__URL`); the script only
reads and re-exports the value and never logs it.

```sh
export ADOPTION_DATABASE_URL='postgresql://...'
src/backend/venv/bin/python3 scripts/adopt_unassigned_work.py \
  --database-url-env ADOPTION_DATABASE_URL \
  --user anser@redhat.com \
  --organization 'OpenShift Services' \
  --actor platform-admin@example.com \
  --reason 'Employer confirmed as OpenShift Services since onboarding'
```

The dry run prints `inventory_digest`, counts, the accounting start and whether a
change is needed. Re-run the dry run after the writer fence; then apply with the
reviewed digest:

```sh
src/backend/venv/bin/python3 scripts/adopt_unassigned_work.py \
  --database-url-env ADOPTION_DATABASE_URL \
  --user anser@redhat.com \
  --organization 'OpenShift Services' \
  --actor platform-admin@example.com \
  --reason 'Employer confirmed as OpenShift Services since onboarding' \
  --expected-digest '<inventory_digest from the fenced dry run>' \
  --writers-fenced --apply
```

Apply re-runs every validation against the locked database. Repeating an applied
adoption is a no-op (no second audit row).

## Verification

After apply, before resuming writers:

1. Confirm the user's organization and that every in-era source carries the
   destination organization name/ID.
2. Open the destination group's usage report and the user administration page;
   confirm the projects and post-era work appear under the organization.
3. Confirm no owner invoice/statement row changed and no project/provider
   resource moved.
4. Confirm exactly one `unassigned_work_adoption` audit row with the expected
   actor and reason.
5. Verify the next organization transfer for this user now passes normal
   validation.

## Limitations

- Work fully before the fresh accounting start remains outside group totals; the
  era boundary is not rewritten. A new attribution era is a separate decision.
- One user per run. Repeat for each reviewed owner.
- Conflicts or materialized cursors require reconciliation first; the tool never
  guesses or splits them.
- After commit, undo is not automated. Restore the verified backup only while
  writers remain fenced; otherwise design a forward correction.
