# Manage stored chats

Each person can store 200 chats per organization by default. Organization
administrators can set a positive limit from 1 to 10,000 in **AI settings →
Storage & history**. The setting is independent of provider configuration,
models and credentials. All studios and purposes count, including legacy,
empty and kept-work conversation shells. Lowering the limit never removes
existing chats. Existing chats remain usable subject to their other access,
provider and storage limits.

At the limit, new persisted chats return `chat_limit_reached` with the caller's
organization count, effective cap and **Manage my chats** destination. Starting
a new browser draft alone does not persist a chat. Failed admission preserves
the question draft. Current clients retain a creation key until a response is
reconciled; repeating that creation does not create another chat. An alert
entry requires an explicit **Open alert chat** submission and reuses the
person's chat for that alert evaluation. Report handoff similarly reuses its
workspace destination without copying the question transcript.

**Manage my chats** is reachable from organization navigation. It lists only
the signed-in person's metadata, 25 rows per page, with search, last meaningful
activity, kept-work and active/unconfirmed-operation indicators. Reading the
list does not renew inactivity. A retained chat whose studio or report is no
longer accessible has a generic label; neither its restricted title nor its
transcript is available through this management surface or its search.
Legacy chats and chats carrying protected context or private work also use
generic labels here, so the metadata list never needs to load or authorize
transcripts. Search does not inspect their original titles.

Choose **Review deletion**, then explicitly confirm erasure. Kept work also
requires an explicit discard of its entire private lineage. A changed chat or
kept-work selection invalidates the short-lived review. Deletion is available
to the owner after studio access changes while they remain an active member
of the organization; it does not grant access to the retained content.

Deletion removes private chat content and requests cancellation where the
existing operation services support it. Independently held execution
reservations, uncertain publication outcomes, audit and spend facts retain
their own lifecycles. Deleting private content cannot recall an already
dispatched repository write, delete published files or remove a studio-owned
report. Backup retention is separate.

Interactive deletion has a two-second database work budget and checks the
related record graph and stored payload sizes before collecting content.
Busy or oversized chats remain intact. A legacy chat beyond the bounded
deletion path requires operator-assisted cleanup; this page does not start
an unbounded background erase or silently remove only part of the chat.
If the database cannot confirm the outcome, the page asks you to return to
My chats to check the current state before trying again.

The storage form displays the inherited operator inactivity policy read-only.
Saving the count does not alter that policy. Inactivity cleanup rechecks
meaningful activity and defers active or uncertain operations. Kept work
retains its private versions and access evidence even after its transcript
expires. Empty kept shells do not count as a new deletion on later sweeps.
See [Data retention](../operations/data-retention.md) for bounded cleanup,
progress and deferred work. Count admission does not impose a transcript byte
limit.
