# Preserved private query recipes

Saving private source captures encrypted recipes for successful queries in its
full inherited authorization lineage. Recipes contain normalized SQL or the
source-description kind, grant and datasource identities, allowed relations,
original execution identity and timestamps, and result/schema digests. They do
not contain result rows or connection credentials. Source queries currently
have no separate parameter binding API; `parameter_identity` is null, and SQL
literals remain part of the encrypted SQL. Recipes never execute a query.

`create_work` and `append_revision` accept `source_query_ids`. An omitted or
`None` selector preserves existing callers' behavior by freezing all inherited
query inputs into the new revision. An explicit empty list freezes source-only
execution. An explicit nonempty list selects actual successful same-chat query
UUIDs. Every inherited policy pin remains independently required. New data
must use new query identities and a new source revision referencing their true
`snapshots/<UUID>.json` paths. Old revisions and Keep pins do not move.

Historical revisions with null `snapshot_query_ids` retain historical mounting
behavior; null never means source-only. Controller arguments cannot replace a
new revision's immutable selection. Selected results must satisfy the source
query result schema; a cleared empty object is unavailable, while a successful
table with zero rows remains valid. Missing inputs require a new authorized
read before execution admission. The normal production controller remains
unavailable without an injected qualified execution authority.

`read_private_recipes` reads an exact owned work/revision through private
authoring tools, reauthorizes its complete lineage, and records trusted model
disclosure pins using the existing authoring access contract. The service
`query_recipes.preserve_revision` explicitly preserves a bounded legacy
revision while original SQL remains available. Retention also preserves
surviving work before clearing SQL, under the existing work/session lock order.
Missing historical SQL is not reconstructed from results or conversation text.
Missing SQL, revoked access, quota exhaustion or capture failure defers the
transaction intact (`deferred_recipe`), without clearing any reconstruction
inputs first.

Each lineage supports at most 64 query recipes, each at most 32 KiB; selected
execution inputs support at most 16 snapshots and 256 KiB combined. Recipes
consume the existing private-work byte and record quotas, including pending
reservations. Recipes are immutable except identical-plaintext encryption
rotation, and cascade with work, account and organization erasure. Grant deletion
or revocation still prevents disclosure; a recipe is not new authority.

This foundation adds no expiry policy, scheduled cleanup, automatic query,
model turn, report execution, or regeneration UI.
