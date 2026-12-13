# Chat interactions

Chat uses the Portal [design system](design-system.md) and the existing assistant
message, evidence, proposal and streaming controllers. The organization and
studio selectors precede the Portal / AI workspace area links. Existing role
checks determine whether the workspace link is available.

## Areas, views and activity

Portal keeps its report catalogue, tools and permitted settings links. The AI
workspace replaces those sidebar contents with private conversation history.
The selected conversation contains a Conversation link and individually named
work items. One main view is open: Conversation, a named Analysis, or a named
Report. Analysis is an optional expanded inspection of the same authorized
result; ordinary answers and tables remain inline.

New chat, search and the conversation list appear directly in the sidebar,
without a collapsible Conversations heading. Within the selected conversation,
the Conversation row is followed directly by named reports and analyses, without
an intervening work heading or disclosure. The shared phone navigation drawer
still opens and closes normally. Conversation, Report and Analysis rows use the
shell's outline icons
alongside their names. Compact rows show Draft, Kept or Changed badges. Drafts
are persisted working versions that configured cleanup may remove. Kept requires matching source and
prepared-output identities when present, not just matching revision numbers. Changed means
work differs from the kept pin. The selected row has one continuous background,
including its ellipsis; navigation and actions remain separate focusable controls.
The selected work's explanation and source/output versions appear below the
list, including whether an older viewed output is the exact kept output.
Conversation selection, page changes and unavailable work clear that detail.
Chat privacy appears once at the conversation heading. Each work row has a
visible ellipsis disclosure beside its name;
its actions open in a bounded popover without selecting the work. Enter or Space
opens the disclosure, Tab reaches actions, and Escape closes it and returns
focus. An open disclosure and focused action survive a current work-list refresh.
Phone controls retain 44px targets and search inputs use 16px text. The workspace
uses the viewport below the utility header; its source link stays in the shared
account menu rather than a second page footer.

The report occupies the available main width, grows to its content height and
uses the page's vertical scroll.
The sidebar scrolls independently only when its list overflows. Report tools
stay at the top of the viewport, and the overlay stays within the viewport.
Publication forms use the same page scroll; code and wide tables retain local
scrolling where needed. Conversation mode keeps its composer visible.
Chat opens beside the preview on wide screens. The author can switch between
docked and floating Chat. Narrow screens retain the floating panel. Both layouts
use the same conversation, composer and message renderer. Closing the panel
leaves any admitted operation running. **Draft report** on a workspace table
stages an editable request with a reference to the selected answer. Only Send
starts a turn. Previous and Next open authorized prepared outputs of the same
work. Browsing an older revision never moves the kept pin.
Activity appears above the composer and is separate from the selected tree row.
Queued requests have not been submitted. A ready output does not automatically
replace the view the person is reading.
Returning to Conversation removes the report frame and stops its reads; reopening
the report reloads its authorized preview and restores supported view state.
Opening a prepared report keeps Chat visible until the isolated frame has its
content height. Slow reads use the shared, cancellable loading indicator; fast
reads add no loading panel. A report switch preserves the outgoing canvas size
while loading. Hidden, cancelled or superseded reads cannot reveal a report.

Conversations, context references, queued requests and view pointers remain
bound to their studio. Workspace drafts use bounded, actor-specific session
storage: up to 25 conversation drafts, each at most 16,000 characters and eight
references. This is browser-tab recovery, not server persistence or a retention
guarantee. Transcripts and report HTML are not stored there. Report navigation
uses conversation/work identifiers in the URL so reload and Back can re-read the
selected authorized output. A changed account or denied authoritative read clears
visible private content. Native report controls and scroll can be restored for
the same work/revision through the package adapter.

## Conversation purposes

The client sends `X-Trellum-Chat-Purpose` on assistant requests and the explicit
purpose when creating a session or submitting a turn:

| Wire value | Surface | History |
| --- | --- | --- |
| `workspace` | Investigation and private report authoring | Workspace conversation tree |
| `report_qa` | Questions about a published report | Separate report-bound private history |
| `portal` | Studio and page assistance | Separate private Portal history |

Purpose and report identity have separate session pointers. A private report's
workspace overlay continues its author's workspace conversation. It does not
create a report-question session. Report questions render no authoring proposals,
private output controls, Queue, Keep or publication controls. Purpose labels and
storage keys do not authorize tools; the server must enforce immutable purpose,
current role, report access, revisions and source policy on every request.

## Context and messages

Add context opens a searchable choice surface with Reports, Data sources and
This chat categories. Choices come from the authorized context endpoint; the
picker has no pages. Selection adds a removable named chip immediately. The picker starts an empty conversation only when needed to bind the selected
references. At most eight `{kind, id, revision?}` references accompany the next message. Signed identifiers and the revision returned by the server are forwarded unchanged;
raw work IDs are never substituted for those selectors. Removing a chip affects future
requests, not an earlier answer or a report-question session's report binding.
Unavailable context reads retain the draft and existing selections.

The renderer supports its escaped Markdown subset, bounded tables, source
metadata and SQL/evidence disclosures. Typed private analysis results use the
same table renderer inline and in the expanded Analysis view. Nulls and empty
results have explicit labels. Named work cards navigate to their own output;
Keep belongs to a report version and is not added beneath ordinary tables.
There is no generated HTML, executable chart specification, arbitrary URL/file
attachment or upload control in this interaction surface.

## Report selection and queue

Restricted native previews use a fixed package adapter and the framework's
review target-identification code. The normal localhost review transport is not
included. The host retains an opaque `sandbox="allow-scripts"` iframe and the
package's exact script-hash CSP. A fixed portal layout script is added only at
display time, with its own exact hash in both parent and frame policies. Stored
report bytes, renderer identity and approval bindings are unchanged. Its separate
channel reports bounded height only; it cannot request host actions. Resize
observations expand and shrink the frame as content changes. Extremely long
documents retain inner scrolling beyond the one-million-pixel height ceiling.
A message channel transferred to that exact frame carries only readiness,
selection and bounded control/scroll state. No
origin privilege, network permission, executable messages or provider access is
granted by that channel.

Select makes native components keyboard targets (Tab, Enter/Space, Escape) and
highlights a native component and adds a named work/revision reference
plus descriptive element/filter context to the draft. Selection submits nothing.
Queue request stores the text and target locally, up to sixteen requests of
2,000 characters each. Requests remain editable and removable. Move requests to
composer transfers a bounded batch and its work/revision references into the
ordinary composer; the person still explicitly sends it. The batch is limited
to eight references and 8,000 characters. A selection or queue entry is not an
authorization grant or evidence of execution.

If an installed renderer does not provide the adapter, Select remains disabled;
Chat, report viewing and the existing preparation/recovery states continue.
Installed framework assets must match their checked-in hash manifest. Changing
Portal JavaScript alone cannot update an already installed renderer or rebuild
existing report outputs.

## Keep, publication and recovery

Keep preserves the selected private report version. It does not publish source
or activate a report. New publication opens a compact sharing approval with
report name, studio destination and Portal access. Opening starts the durable
report check automatically. The visible sharing notice comes from the server;
report files are available under closed, optional Technical details. No second
report preview or file-opening receipt is required for the combined approval.
Publish report requires a current disclosure with dispatch available, plus the
author's checkbox approval. It queues the repository save and portal activation
together. Missing validated output or publishing setup keeps the action unavailable.
Closing preserves running work without approving
or cancelling it. The form hides the report toolbar and canvas without removing
the native frame. Back to report resumes authorized status checks and preserves
the report's filters and the unsent conversation draft.

Restricted includes administrators and developers. Studio viewers includes
viewers with full studio access. Administrators can add existing eligible groups
through Change access using the shared searchable picker. Developers cannot
browse those choices. Group membership changes continue to affect access.
A reviewed audience survives a different studio default; only a genuinely new
review initializes from the authorized metadata default. An access or source
change clears approval and starts a new check. Expired reviews renew from the
retained check's audience. When that access metadata is unavailable, the fresh
check starts Restricted with no selected groups and requires new approval.

A confirmed save without live availability says Saved, but not available in the
portal. Only actual live availability says Report published. An uncertain write
keeps its operation UUID for read-only reconciliation and is never replayed.
Only opaque operation UUIDs are stored by the publication controller, scoped to
actor, studio/session and work. Server discovery restores flows in a fresh tab.

Existing Git-only publication history and native-source replacement retain the
legacy exact-file review and separate approval contract. Replacement still
requires real file inspection and makes no Git write. The combined approval is
never submitted to that path.

The existing live-stream, durable-run, preview, publication and cancellation
services remain authoritative. Stop requested is distinct from acknowledged
cancellation. A lost write acknowledgement remains unconfirmed and is never
silently replayed. Retained drafts, cards, browser bindings or model prose do not
establish current access, successful execution, publication or activation.

Private chat means that other studio members do not see the conversation or its
temporary/kept drafts in their lists. Requests can reach the configured provider;
operator access and the actual retention policy still apply. Repository readers
can read published files independently of Portal visibility.

## Speaker identity and AI availability

Every chat surface uses explicit You and Trellum text labels. You appears in a
right-aligned soft teal bubble; Trellum appears on a neutral left surface.
Streaming and restored messages share this renderer. Application failures and
progress appear above the composer, separate from authored messages.

AI setup does not remove authorized saved conversations. Missing configuration,
disabled AI and connection setup failures keep unsent text editable. Organization
admins can open the existing AI settings; other members are directed to an admin.
Chat availability is separate from execution and preview readiness. Discovering a
model does not establish compatibility.

While visible, the shared controller makes bounded, abortable availability reads
with backoff after failures. Focus and visibility return recheck readiness; hidden
and departed surfaces abort their reads. Sending resumes only after a successful
current check. Recovery never submits a draft or retries a provider message.
Unchanged suggestion and setup controls retain keyboard focus across these
checks. If a focused control disappears, focus returns to the editable composer.
Changed or denied account access clears private content and browser drafts.
Server admission remains authoritative for each message and continuation.

### Retained source and regeneration

Expired private work stays in its owning Chat with its original Keep identity.
**Regenerate / Open in Chat** restores an authorized work reference and appends
an unsent current-data request without overwriting an existing draft. Sending,
fresh queries, revisions and execution remain explicit authoring actions.

Expired native reports offer **Regenerate** to authorized full-studio developers;
viewers see **Ask a studio developer**. The action admits bounded repository
source import into the current actor's own workspace, without reading the
previous author's private Chat. The Chat notice distinguishes preparing,
needs-input, cancellation and unavailable execution. Status polling stops while
hidden or unmounted, and recovery reads the same durable identity. Import is not
a successful generation. Exact schema-4 source review and explicit replacement
approval follow a separately authorized successful source-only build.
