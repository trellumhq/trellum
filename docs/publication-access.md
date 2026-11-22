# Publication audiences

Publication reviews accept the existing `private` and `studio` strings, or an
exact object with `audience` and `grants`. `grants` contains at most 128 distinct,
positive PermissionGroupGrant IDs. Decimal string IDs are accepted and
canonicalized to sorted integers. Studio audiences require an empty grant list.
HTTP audience responses use decimal strings to preserve full-size database IDs
in browsers; the signed review keeps its original integer representation.
Private reports retain administrator/developer access and may add existing
Viewer grants from the same organization and studio. Groups with inherited
administrator/developer authority are excluded. Publishing does not create groups,
studio grants, direct-person access or memberships.

Only current studio administrators may enumerate or select grants. Developers
retain the existing private/studio choices. The session-scoped
`publication-access` endpoint returns the default report audience, administrator
capability, selected-access readiness and a same-origin group-choice URL when
available. `publication-access/groups` accepts GET and the shared read-only JSON
POST fallback. It returns all choices through 500; larger collections return up
to 25 search matches, preserve authorized selected choices and set
`pagination.searchable` to true. It never offers visible pagination. Both reads
are private and no-store, require an owned cookie-session conversation, and
reject impersonation and bearer API keys.

Reviews bind exact grant IDs and the group/studio/role/scope identities behind
them. Preparation, review reads, publisher fresh-review checks and activation
revalidate these identities and administrator authority. Missing, moved or
changed grants invalidate approval; they are never silently omitted. Group
membership remains dynamic: adding or removing members changes reader access
through the existing permission resolver. Empty-grant historical snapshots keep
their original digest and disclosure meaning.

Activation locks selected groups, the studio and existing grants with nowait
locks. The report is a new row with no competing locker. Fresh review reads
inside publication transactions hold those locks through the local permit commit.
If a grant changes groups while those locks are acquired, the operation refuses
the changed mapping. It inserts ReportPermissionGrant assignments in the same transaction
as report creation, native output and the activation audit. Assignment or audit
failure rolls the whole activation back. No schema migration is needed.

Existing native regeneration continues to bind the report's assignment IDs in
its separate access fingerprint and replaces only output. It preserves existing
group assignments; it does not use a new publication audience to change them.

Native source replacement retains its existing policy bounds: at most 128 report
assignments and at most 512 rows in each locked authority collection, including
organization groups, group memberships and studio grants across the organization.
Publication choice search can browse larger group collections; that does not
remove the replacement path's independent authority bound. A larger policy can
therefore refuse native regeneration/replacement even though publication choices
remain available.
