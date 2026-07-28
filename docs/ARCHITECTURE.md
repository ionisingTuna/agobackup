# Architecture

## Shape of the thing

One process, one container, one language.

```
┌──────────────────────────────── agobackup container ───────────────────────────────┐
│                                                                                    │
│   FastAPI ──► Jinja templates + vendored htmx          (web/)                       │
│      │                                                                              │
│      ├──► SQLAlchemy ──► SQLite  /data/agobackup.sqlite                             │
│      │                                                                              │
│      ├──► APScheduler ──┐                                                           │
│      │                  │                                                           │
│      └──► worker thread ┴──► backup runner  (backup/runner.py)                      │
│                                   │                                                 │
│                    ┌──────────────┼──────────────┐                                  │
│                    ▼              ▼              ▼                                  │
│              AGOL client    item capture    storage backend                         │
│               (agol/)         (agol/)        (storage/)                             │
└────────────────────────────────────┬───────────────────────────────────────────────┘
                                     ▼
                     /backups  or  s3://bucket/prefix
```

No Redis, no Celery, no Postgres, no Node build step. A backup tool for a
small GIS team runs a handful of jobs a day; a broker would be more moving
parts to break than work to schedule. The `arcgis` Python package is
deliberately absent too, because it brings the better part of a gigabyte of
scientific stack to call REST endpoints that `httpx` calls in twenty lines.

## Module map

| Module | Responsibility |
|---|---|
| `config.py` | Environment-driven settings, one `Settings` object |
| `models.py` | SQLAlchemy 2.0 declarative models |
| `db.py` | Engine, session scope, SQLite pragmas (WAL) |
| `crypto.py` | Fernet credential encryption, scrypt password hashing |
| `scheduler.py` | APScheduler wiring; schedules live in our DB, not the host crontab |
| `agol/client.py` | Portal REST session: tokens, retries, quota backoff, streaming downloads |
| `agol/inventory.py` | Resolving a plan's selection into concrete items |
| `agol/export.py` | Portal export operation and the `/query` fallback |
| `agol/items.py` | Item definition, data, resources, sharing, related items |
| `agol/restore.py` | Overwrite, publish, definition push, reference rewriting |
| `storage/` | `StorageBackend` interface + local and S3 implementations |
| `backup/runner.py` | Snapshot orchestration |
| `backup/manifest.py` | The manifest written into every snapshot |
| `backup/retention.py` | Pure GFS logic, no I/O, heavily tested |
| `backup/verify.py` | Re-hashing stored objects against the manifest |
| `web/` | Routes, templates, static assets |

## Threading model

The web layer never blocks on a backup. `run_plan` executes in a worker
thread, spawned directly for manual runs, by APScheduler for scheduled ones.
Inside a run, item capture fans out across a small thread pool
(`AGOBACKUP_EXPORT_CONCURRENCY`, default 2, deliberately low because the
ArcGIS Online API quota is org-wide and shared with all other traffic).

Worker threads never touch the database. They do network and disk work and
return an `ItemOutcome`; the orchestrating thread persists results. That
keeps SQLAlchemy sessions single-threaded without any locking.

## Snapshot layout

Snapshots are plain files. Nothing about restoring your data should require
agobackup to be running, or even to still exist.

```
riverside/nightly-everything/2026-07-27_0200-41/
  manifest.json
  items/<itemId>/
    item.json  data.json  sharing.json  related.json
    resources/...  thumbnail/...
    data/data.gdb.zip
```

Folders are named after the organization and plan, slugified via
`naming.py`, which also dodges Windows reserved names like `CON`, because
somebody will be browsing this in Explorer a year from now with no idea what
`plan-3` was. Timestamps are rendered in the plan's own timezone; a folder
stamped 00:12 for a backup watched running at 17:12 is a support ticket
waiting to happen. The trailing snapshot id keeps two runs that start in the
same minute apart.

Renaming a plan changes where *future* snapshots go. Existing ones keep the
`key_prefix` recorded on their own row, so nothing is orphaned, retention
still prunes them, and verification still finds them.

## Every snapshot is a full backup

There is no chain. Restoring from any snapshot gives you the complete state
as of that moment, with no "find the last full backup, then apply the
differentials since" as a database restore would require, and no way for one
snapshot's deletion to damage another.

Unchanged layers are not re-*downloaded*, but they are still *present* in
every snapshot that contains them: the payload is hard-linked (local disk) or
server-side copied (S3) into the new snapshot, and that snapshot's manifest
points at its own copy. This is the synthetic-full model, the same thing
Time Machine and restic do, and it means the deduplication is purely a
storage optimisation, invisible to restore.

Two honest caveats:

* **Hard links mean shared inodes.** Deleting a snapshot decrements the link
  count; the bytes survive while any snapshot still references them. Nothing
  is ever modified in place, so no snapshot can be altered by another's
  deletion. There's a test for exactly this.
* **On S3 this saves bandwidth, not storage.** `copy_within` issues a real
  server-side copy, so thirty snapshots of an unchanged layer are thirty
  stored objects. Skip-unchanged still avoids re-exporting and re-uploading,
  which is the expensive part, but content-addressed blob storage with
  reference counting is the fix and it's on the roadmap.

Deliberately *not* content-addressed chunking like restic does today: exported
geodatabases are opaque zips that dedup poorly at the block level, so
chunking would buy little. Whole-object content addressing would buy plenty
on S3, which is the distinction worth acting on.

## Deciding whether a layer changed

The most dangerous logic in the tool, because the failure is silent.

**An ArcGIS item's `modified` timestamp does not move when its features are
edited.** Measured against a real organization: four of eight hosted layers
had data edited months after the item's timestamp last changed. Anything that
keys "nothing changed" off that timestamp will eventually ship a backup
missing real data, and nobody will find out until they need it.

So `agol/export.py::data_fingerprint` combines the item's `modified` (which
catches schema and configuration changes) with the newest
`editingInfo.lastEditDate` across every layer and table in the service (which
catches data edits). The service resource won't return those in one request;
`returnUpdates` comes back empty on ArcGIS Online, so each layer is asked
individually.

When any part of that is unknowable, the fingerprint is `None` and the layer
is re-exported. The asymmetry is the whole point: re-exporting something
unchanged costs time, skipping something that changed costs the data.

## Not taking the customer's server down

ArcGIS Online is Esri's problem: elastic, shared, rate-limited at the org
level. ArcGIS Enterprise is somebody's server sitting in somebody's rack,
and it behaves nothing like it. Requesting the REST endpoint of a service
there wakes an ArcSOC process for that service. Do that across a site with a
thousand registered services and the site falls over, which is exactly what
happened to one organization evaluating a commercial backup product.

So agobackup treats the two differently, and defaults to cowardice:

- **Portal kind is detected**, not configured: `/portals/self` returns
  `isPortal: true` for Enterprise. Stored on the organization.
- **Enterprise portals are paced at one item at a time, one request per
  second** (`Organization.effective_interval_ms` / `effective_concurrency`),
  against 2 items and 50 ms for ArcGIS Online. Both are overridable per
  organization in the UI, because pacing is a property of what the far end
  can survive rather than of any one plan.
- **Registered services are never contacted at all** unless a plan explicitly
  opts in. `InventoryItem.is_hosted` keys off the `Hosted Service` type
  keyword; anything with a URL that isn't hosted gets its item definition
  captured and its data left alone. The data behind those services lives in
  an enterprise geodatabase the organization is presumably already backing
  up by other means. Reading it through the service layer is both slower and
  far more dangerous than whatever they already do.

The opt-in exists, off by default, with the consequence spelled out next to
the checkbox. A backup that finishes an hour sooner is no consolation if it
took the server down with it.

## Long runs, interruption and overlap

A first backup of a whole organization is not a five-minute job. Several
thousand items, each hosted feature layer exported from scratch, against an
API quota shared with everything else hitting the org. That is measured in
hours or days. Three consequences fall out of that, and all three are
handled rather than hoped away:

**A run outliving its own schedule.** `run_plan` claims the plan under a
lock and refuses to start if a run is already in flight, raising
`PlanAlreadyRunning`. The scheduler treats that as expected; the web UI
sends you to the running snapshot instead. The skip is written to the
*running* snapshot's log, the one place somebody hunting for last night's
missing run will actually look.

**Interruption.** Runs execute in-process, so a container restart kills
them. `reap_interrupted_runs()` at startup marks any snapshot still recorded
as running as failed, with an explanation. Without it a dead job advertises
itself as alive forever.

**Starting over.** This is the one that matters. `_previous_item_index`
deliberately reads items from recent snapshots *of any status*, including
failed and cancelled ones. A run killed at hour 40 has still captured
thousands of items; the next attempt re-links the unchanged ones in seconds
and continues from there. Reading only successful snapshots would mean a
backup longer than the gap between restarts could never complete, and a
plan that can never finish is worse than no plan at all. Items that
previously *failed* are excluded, because those are exactly the ones worth
retrying.

## Why not incremental (yet)

ArcGIS Online does expose real change tracking: `extractChanges` with cached
`layerServerGens`, or sync replicas. Both work, and both come with
prerequisites: the `ChangeTracking` capability is mutually exclusive with
`Sync`, enabling either grows feature storage (and therefore credits), and a
generation older than the service's `minServerGen` forces a full re-capture
anyway.

Snapshot-plus-skip-unchanged gets most of the storage win for none of that,
so it ships first. `extractChanges` is on the roadmap as an opt-in per plan.

## Error handling that matters

Two ArcGIS behaviours cause most silent backup failures, and both are handled
centrally in `agol/client.py`:

1. **HTTP 200 with an error body.** A failed portal request returns
   `{"error": {...}}` under a 200 status. Every response goes through
   `_check_payload`, which raises a typed exception.
2. **Undocumented org-wide API quota.** Community reports put it near
   6,000 to 10,000 calls/minute across *all* traffic to the org. The client
   paces its own requests and backs off on codes 10007 / 6984.

A third belongs to `agol/export.py`: the temporary export item the portal
creates consumes file-storage credits until deleted, so it is removed in a
`finally` block and a failure to clean up is logged loudly.
