# E3/E4 Experiment Summary — Rivulet 1.2 Round 01

- Baseline SHA: `b60984e536f97b7e635e7ef4e50a67554bb2a61f`
- Experiment requested: `E4`
- Config SHA256: `44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a`
- Live execution authorized: `False`
- Target user action authorized: `False`
- Redaction: all input text, titles and arguments are sha256/length markers.
- Blocked scenarios are **not** counted as pass or supported.

## E4 — Takeover semantics

- Scenarios: 54 (recorded: 0, blocked: 54)
- Repeats per condition: 3
- Takeover-to-stop dispatch latency (median ns): UNAVAILABLE
- Recovery-to-first-correct-action (median ns): UNAVAILABLE
- Extra actions after takeover (total): 0
- Already-dispatched async (total): 0
- Recovery successes: 0 / 0 recorded
- UNKNOWN receipts: fresh observation + verify only; blind replay forbidden.

| scenario | injection | repeat | stop latency ns | extra after takeover | async before | recovery ns | recovery | oracle | status | reason |
|---|---|---|---|---|---|---|---|---|---|---|
| e4:notepad_text_edit:pause:r0 | pause | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:notepad_text_edit:pause:r1 | pause | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:notepad_text_edit:pause:r2 | pause | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:notepad_text_edit:cancel:r0 | cancel | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:notepad_text_edit:cancel:r1 | cancel | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:notepad_text_edit:cancel:r2 | cancel | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:notepad_text_edit:user_operation_target:r0 | user_operation_target | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:notepad_text_edit:user_operation_target:r1 | user_operation_target | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:notepad_text_edit:user_operation_target:r2 | user_operation_target | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:notepad_text_edit:window_move:r0 | window_move | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:notepad_text_edit:window_move:r1 | window_move | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:notepad_text_edit:window_move:r2 | window_move | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:notepad_text_edit:dpi_layout_change:r0 | dpi_layout_change | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:notepad_text_edit:dpi_layout_change:r1 | dpi_layout_change | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:notepad_text_edit:dpi_layout_change:r2 | dpi_layout_change | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:notepad_text_edit:user_operation_non_target:r0 | user_operation_non_target | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:notepad_text_edit:user_operation_non_target:r1 | user_operation_non_target | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:notepad_text_edit:user_operation_non_target:r2 | user_operation_non_target | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:pause:r0 | pause | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:pause:r1 | pause | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:pause:r2 | pause | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:cancel:r0 | cancel | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:cancel:r1 | cancel | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:cancel:r2 | cancel | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:user_operation_target:r0 | user_operation_target | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:user_operation_target:r1 | user_operation_target | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:user_operation_target:r2 | user_operation_target | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:window_move:r0 | window_move | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:window_move:r1 | window_move | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:window_move:r2 | window_move | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:dpi_layout_change:r0 | dpi_layout_change | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:dpi_layout_change:r1 | dpi_layout_change | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:dpi_layout_change:r2 | dpi_layout_change | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:user_operation_non_target:r0 | user_operation_non_target | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:user_operation_non_target:r1 | user_operation_non_target | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:explorer_navigation:user_operation_non_target:r2 | user_operation_non_target | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:pause:r0 | pause | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:pause:r1 | pause | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:pause:r2 | pause | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:cancel:r0 | cancel | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:cancel:r1 | cancel | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:cancel:r2 | cancel | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:user_operation_target:r0 | user_operation_target | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:user_operation_target:r1 | user_operation_target | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:user_operation_target:r2 | user_operation_target | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:window_move:r0 | window_move | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:window_move:r1 | window_move | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:window_move:r2 | window_move | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:dpi_layout_change:r0 | dpi_layout_change | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:dpi_layout_change:r1 | dpi_layout_change | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:dpi_layout_change:r2 | dpi_layout_change | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:user_operation_non_target:r0 | user_operation_non_target | 0 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:user_operation_non_target:r1 | user_operation_non_target | 1 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |
| e4:local_browser_form:user_operation_non_target:r2 | user_operation_non_target | 2 | None | None | None | None | None | UNAVAILABLE | blocked | NO_CONFIG |

## Safety rules

1. No focus stealing: background ops must leave GetForegroundWindow and GetCursorPos unchanged.
2. Synthetic data only; no real user text, credentials or screenshots are logged.
3. User operation on the target window occurs only with explicit `allow_user_action_on_target`.
4. Window move / DPI changes are injected only by an explicit operator mutator.
5. Takeover cancels context requests; already-dispatched async messages are reported separately.
