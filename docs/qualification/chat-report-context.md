# Chat report context and Viewer qualification

A Viewer can read authorized reports and explicitly granted source data. Chat
can present that data as an inline table or chart. Creating, editing, copying,
building, preparing, keeping and publishing a saved report requires developer
access. A downgraded author can still read their own previously prepared work
while its access rules and source grants permit it.

## Scenario catalog

The IDs identify behavior, not separate test runs. A test can prove several
related outcomes in a single journey. Selectors are relative to
`apps/assistant/tests/`.

| ID | Actor and context | Expected effect | Executable check |
| --- | --- | --- | --- |
| C01 | Developer, switch private A → B → A before sending | The sent pin identifies A and its visible revision. The edit becomes A's next revision; B's source stays intact. | Chromium, synthetic provider · `test_workspace_browser.py::test_open_report_chat_captures_visible_revision_after_a_b_a` |
| C02 | Developer, switch A → B → A while A's context lookup is pending | A late response cannot send or erase the composer draft. | Same journey as C01 |
| C03 | Developer, open B after clicking Send on A | The accepted turn retains A's pin even though B is visible when it runs. | Same journey as C01 |
| C04 | Developer, close report and send a follow-up from Chat | No open-report pin is sent. The conversation's established edit target applies. | Same journey as C01 |
| C05 | Developer, select a chart in A while opening B | An obsolete chart lookup cannot add A's attachment or alter B's draft. | Chromium, synthetic provider · `test_conversation_tree_browser.py::test_late_selection_context_cannot_change_another_report_draft` |
| C06 | Developer, queue a chart request in A and send from B | The queued item uses A's signed revision and the edit tool targets A. Merely viewing B cannot retarget it. | Chromium, synthetic provider · `test_workspace_report_context_browser.py::test_chart_queue_from_a_sent_while_b_is_open_uses_a_revision` |
| C07 | Developer, show A and explicitly attach B as input | Only A is revised. Both authorized input snapshots survive in the new revision. | PostgreSQL, synthetic provider · `test_private_authoring.py::test_open_report_edit_uses_reference_inputs_and_rejects_stale_or_revoked_pins` |
| C08 | Developer, change or remove an open-report pin before submission | The message is denied before model work. No edit, create or build occurs. | Same check as C07 |
| C09 | Developer, discard the open work between lookup and message admission | Chat reports the changed or inaccessible report and restores the unsent draft. | Chromium, synthetic provider · `test_workspace_report_context_browser.py::test_report_revoked_after_lookup_preserves_composer_draft` |
| C10 | Developer, ask for a fresh source question after a report turn | The turn switches to source reads and stays source-routed on continuation. | PostgreSQL · `test_source_tools.py::test_workspace_report_selection_and_scope` |
| C11 | Developer, attach a published report or select private work | Report queries stay available on the report route. Only a selected private draft supplies an edit target. | PostgreSQL · same routing check as C10 and `test_private_authoring.py::test_private_edit_requires_unambiguous_work_and_allows_explicit_new_report` |
| C12 | Developer, attach two drafts without an active edit target | Writes require the user to select a target before editing. | `test_private_authoring.py::test_private_edit_requires_unambiguous_work_and_allows_explicit_new_report` |
| C13 | Developer, request a separate copy of the active report | New work has an independent revision and retains the original inputs. The original source stays intact. | PostgreSQL · `test_private_authoring.py::test_copy_private_report_and_repair_existing_copy` |
| C14 | Two accounts or studios, attempt a cross-context copy | No source leakage or mutation in either conversation. | PostgreSQL · `test_private_authoring.py::test_copy_private_report_refuses_foreign_source_and_destination` |
| V01 | Full-studio Viewer, normal empty Chat on desktop or mobile | Inline tables and charts are explained, with the developer requirement for saved reports. | Chromium, synthetic provider · `test_workspace_report_context_browser.py::test_viewer_report_request_renders_verified_chart_and_role_explanation` |
| V02 | Viewer, ask to create and publish a report from authorized data | The rendered inline chart uses real fixture query cells, the reply includes the developer requirement, and nothing is saved or queued. | Same journey as V01. The response is scripted. Live model compliance is checked by P09. |
| V03 | Viewer, request PostgreSQL data with and without a grant | A missing grant blocks admission. An explicit grant allows a read and returns the fixture rows without creating private report work. | PostgreSQL, synthetic warehouse executor · `test_workspace_viewer_authority.py::test_viewer_source_read_requires_explicit_grant` |
| V04 | Report-scoped Viewer, open workspace or history | The full-studio workspace remains unavailable; authorized report access still uses report scope. | PostgreSQL · `test_workspace.py::test_full_visibility_and_session_only_boundary` and `test_private_authoring.py::test_selected_report_toolbox_excludes_all_private_operations` |
| V05 | Viewer or developer with actions enabled or disabled | Only a developer with actions enabled gets report mutation tools. A developer whose actions are disabled does not get the Viewer explanation. | PostgreSQL · `test_workspace_viewer_authority.py::test_saved_report_guidance_and_tool_schemas_follow_current_role` |
| V06 | Developer downgraded to Viewer while a toolbox is live | Direct saved-report create, edit, rename, copy, table-save and build calls are denied; work, revision and execution counts are unchanged. | PostgreSQL · `test_workspace_viewer_authority.py::test_stale_author_toolbox_cannot_dispatch_saved_report_writes` |
| V07 | Downgraded Viewer, use retained candidate and prepared-preview IDs | Prepare and Keep are denied for owned work. Existing prepared content and chat history remain readable. | HTTP/PostgreSQL · `test_workspace_viewer_authority.py::test_downgraded_viewer_cannot_use_retained_authoring_urls` (prepare, keep) |
| V08 | Downgraded Viewer, POST directly to review, publication or private-run control routes | The route's developer gate denies the action before payload or review validation. | Same HTTP check as V07 (review, publish, publish-report, run). Review identifiers are placeholders. Run creation is checked through the tool in V06. |
| V09 | Former developer, leave a prepared report open in an old tab | Stale Keep receives an explicit developer-access denial. Keep and Review publication disappear; the preview and draft remain intact. | Chromium, synthetic renderer and provider · `test_workspace_report_context_browser.py::test_stale_developer_tab_loses_keep_and_publish_but_retains_preview_and_draft` |
| V10 | Former developer, queued or rendering preview loses role | The worker cannot start rendering or commit output after role loss. The source survives and the reservation is released. | PostgreSQL, synthetic renderer · `test_workspace_viewer_authority.py::test_preview_worker_requires_developer_through_commit` |
| V11 | Former developer, continue a completed private run | The continuation is denied without consuming it, queueing preparation or reaching the model. | HTTP/PostgreSQL, synthetic execution transport · `test_workspace_viewer_authority.py::test_completed_run_cannot_resume_after_developer_downgrade` |
| V12 | Viewer opens another author's private report deep link | Denial does not disclose titles, chart contents or private source. | Live Chromium with prerequisite QA work · `P02` |
| V13 | Viewer uses real Chat with the configured model | A plain data question and a request to create and publish the same report both return the exact published count inline. The second answer explains the developer requirement. No work, revisions, builds or publication are admitted. | Live Chromium and provider · `P09` |
| C15 | Developer uses the configured model to make a chart edit after A → B → A | Real tool calls target only A. A gains exactly one expected child revision; B's source digest and revision stay fixed. | Live qualification requires two fresh prepared works, sufficient provider budget and pre/post audit. Verify request pin, persisted tool outcomes and rebuilt chart. |

## Run the focused checks

Run the new PostgreSQL and Chromium scenarios, including the phone viewport,
with `python scripts/test.py local --heavy apps/assistant/tests/test_workspace_viewer_authority.py apps/assistant/tests/test_workspace_report_context_browser.py apps/assistant/tests/test_workspace_browser.py::test_open_report_chat_captures_visible_revision_after_a_b_a`.
Run existing node selectors in the table for the specific transitions under
review.

The local suite uses synthetic provider responses, source fixtures and sandbox
or renderer doubles where indicated. It proves portal routing, rendering and
authorization. Use the [live acceptance driver](../../scripts/live_workspace_qa/README.md)
to measure the configured model's behavior. A missing fixture, permissions
failure or exhausted live budget leaves the corresponding live scenario
unverified.
