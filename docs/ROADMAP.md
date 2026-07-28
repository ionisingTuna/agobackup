# Roadmap

## Now (v0.2 — what exists)

- Connect ArcGIS Online / Enterprise organizations, with encrypted credentials
- Selection by all, folder, tag, owner, group or explicit item IDs
- Feature layer export to File Geodatabase, with `/query` → GeoJSON fallback
- Item definitions, resources, thumbnails, sharing state, related items
- Local and S3-compatible storage
- Built-in scheduling with cron expressions and timezones
- GFS retention with a preview of what pruning would delete
- Skip-unchanged deduplication via hard links / server-side copy
- SHA-256 + feature-count manifests, on-demand verification
- Healthcheck pings, live run log in the UI
- An activity log that outlives what it describes, so a deleted backup can
  still account for itself

- **Restore, from the browser**: download any artifact; put data back into the
  existing layer (keeping its item ID and service URL); push a saved web map or
  app configuration back over a broken one; or publish the backup as a new item.
  Every restore is recorded, and dry run is the default.

- **Reference rewiring.** After restoring something as a new item, agobackup finds
  every map and app that pointed at the original and offers to repoint them at the
  copy — both the item reference and the hard-coded service URL, which web maps
  store separately. Reads the live document rather than the backed-up one, so edits
  made since the backup survive. Dry run first, and it's idempotent.

## Next (v0.3)

- **Content-addressed payload storage.** Today an unchanged layer is hard-linked
  on local disk (free) but server-side copied on S3 (not free). Storing payloads
  by content hash with reference counting would give object storage the same
  deduplication local disk already gets. Matters most for exactly the orgs that
  need S3: big ones.
- **Restore a whole snapshot** in dependency order, not just one item at a time.
- **Web map version history** — the JSON is already captured on every run;
  browsing and diffing it is a small step from here and something none of the
  paid tools do well.

## Then

- **Cross-org restore / migration.** Clone a snapshot into a different
  organization, rewriting item IDs and service URLs as it goes. This is the
  feature people pay four figures a year for.
- **True incremental** via `extractChanges` + cached `layerServerGens`, opt-in
  per plan, falling back to a full capture when the generation is too old
- **Scheduled verification**, including rotating-subset checks and automated
  test restores to a scratch item
- **Users, groups and org settings** backup
- **Second destination per plan**, so one run satisfies 3-2-1 on its own
- **Client-side encryption** for untrusted object storage
- **Notifications** beyond healthchecks: email, Slack, generic webhook
- **Attachment-only mode** for layers where attachments dwarf the features

## Explicitly not planned

- **Preserving item IDs on restore.** ArcGIS Online will not do it. Any tool
  claiming otherwise is creating a new item and rewriting references, which is
  what we do — but we say so.
- **Backing up non-hosted services.** A registered map or image service points
  at data we don't hold; we capture the item definition and nothing more.
- **A hosted SaaS version.** Run it yourself; that's the point.
