# E3/E4 Experiment Summary — Rivulet 1.2 Round 01

- Baseline SHA: `b60984e536f97b7e635e7ef4e50a67554bb2a61f`
- Experiment requested: `E3`
- Config SHA256: `44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a`
- Live execution authorized: `False`
- Target user action authorized: `False`
- Redaction: all input text, titles and arguments are sha256/length markers.
- Blocked scenarios are **not** counted as pass or supported.

## E3 — Background capability matrix

- Scenarios: 48 (recorded: 0, blocked: 48)
- Supported: 0 / 0 recorded
- Oracle-correct: 0 / 0 recorded
- Focus/cursor invariant violations: 0

| scenario | state | action | supported | correctness | oracle | focus/cursor invariant | status | reason |
|---|---|---|---|---|---|---|---|---|
| e3:notepad:foreground:invoke:0 | foreground | invoke | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:notepad:foreground:set_value:1 | foreground | set_value | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:notepad:foreground:click:2 | foreground | click | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:notepad:foreground:scroll:3 | foreground | scroll | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:notepad:occluded:invoke:4 | occluded | invoke | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:notepad:occluded:set_value:5 | occluded | set_value | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:notepad:occluded:click:6 | occluded | click | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:notepad:occluded:scroll:7 | occluded | scroll | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:notepad:minimized:invoke:8 | minimized | invoke | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:notepad:minimized:set_value:9 | minimized | set_value | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:notepad:minimized:click:10 | minimized | click | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:notepad:minimized:scroll:11 | minimized | scroll | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:explorer:foreground:invoke:12 | foreground | invoke | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:explorer:foreground:set_value:13 | foreground | set_value | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:explorer:foreground:click:14 | foreground | click | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:explorer:foreground:scroll:15 | foreground | scroll | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:explorer:occluded:invoke:16 | occluded | invoke | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:explorer:occluded:set_value:17 | occluded | set_value | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:explorer:occluded:click:18 | occluded | click | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:explorer:occluded:scroll:19 | occluded | scroll | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:explorer:minimized:invoke:20 | minimized | invoke | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:explorer:minimized:set_value:21 | minimized | set_value | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:explorer:minimized:click:22 | minimized | click | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:explorer:minimized:scroll:23 | minimized | scroll | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:local_browser:foreground:invoke:24 | foreground | invoke | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:local_browser:foreground:set_value:25 | foreground | set_value | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:local_browser:foreground:click:26 | foreground | click | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:local_browser:foreground:scroll:27 | foreground | scroll | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:local_browser:occluded:invoke:28 | occluded | invoke | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:local_browser:occluded:set_value:29 | occluded | set_value | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:local_browser:occluded:click:30 | occluded | click | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:local_browser:occluded:scroll:31 | occluded | scroll | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:local_browser:minimized:invoke:32 | minimized | invoke | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:local_browser:minimized:set_value:33 | minimized | set_value | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:local_browser:minimized:click:34 | minimized | click | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:local_browser:minimized:scroll:35 | minimized | scroll | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:non_standard:foreground:invoke:36 | foreground | invoke | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:non_standard:foreground:set_value:37 | foreground | set_value | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:non_standard:foreground:click:38 | foreground | click | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:non_standard:foreground:scroll:39 | foreground | scroll | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:non_standard:occluded:invoke:40 | occluded | invoke | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:non_standard:occluded:set_value:41 | occluded | set_value | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:non_standard:occluded:click:42 | occluded | click | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:non_standard:occluded:scroll:43 | occluded | scroll | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:non_standard:minimized:invoke:44 | minimized | invoke | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:non_standard:minimized:set_value:45 | minimized | set_value | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:non_standard:minimized:click:46 | minimized | click | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |
| e3:non_standard:minimized:scroll:47 | minimized | scroll | None | None | UNAVAILABLE | None | blocked | NO_CONFIG |

### Common supported subset vs foreground CUA

- UNAVAILABLE: FOREGROUND_BASELINE_NOT_CONFIGURED (never fabricated)

## Safety rules

1. No focus stealing: background ops must leave GetForegroundWindow and GetCursorPos unchanged.
2. Synthetic data only; no real user text, credentials or screenshots are logged.
3. User operation on the target window occurs only with explicit `allow_user_action_on_target`.
4. Window move / DPI changes are injected only by an explicit operator mutator.
5. Takeover cancels context requests; already-dispatched async messages are reported separately.
