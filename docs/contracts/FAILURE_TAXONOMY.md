# Failure taxonomy

Status: draft, revision 1 (2026-12-19, week 5). Lists the failures Actraforge is built for, what the
caller sees, what must follow, and how the lab produces each one. Section 1 is complete for week 5.
Section 2 (runtime failures) is filled in weeks 8 and 11, section 3 (agent behaviour) in week 22.

The list is not complete for real systems. It covers what the lab can produce and test.

## 1. Target and network failures

"Lab fault" names the simulator setting (`SIMULATED_TARGET.md` §4, `SIMULATED_FAULTS.md` §3–§5).
"Rows" are the expected results that show the behaviour.

### 1.1 Within the target's declarations

| # | Failure | Lab fault | What the caller sees | What must follow | Rows |
| --- | --- | --- | --- | --- | --- |
| TF-01 | The request is lost. | `LOSE_REQUEST` | A timeout. | Unknown, not failed. Write again only with the same key in an open window, or after proof that nothing was applied. | S-04, S-14, F-04, F-10 |
| TF-02 | The answer is lost. | `LOSE_RESPONSE` | The same timeout. | Unknown, not failed. Find out before writing again. | S-02, S-13, F-05 |
| TF-03 | The request arrives after the caller gave up. | `DELAY_REQUEST` | The same timeout; "not found" for a while. | "Not found" proves nothing. A late arrival must not become a second effect. | F-06, F-07, F-11, F-14, F-15, F-16 |
| TF-04 | The network delivers one request twice. | `DUPLICATE_REQUEST` | Nothing unusual. | With deduplication, one effect. Without it the caller cannot prevent a second one; the limit is documented. | F-12, F-13, F-17 |
| TF-05 | The device is offline and the command waits. | offline period | "Queued". | Queued is not applied. No second write while the first can still run. | F-02 |
| TF-06 | The command expires before it runs. | offline period, `expires_at` | "Queued", later "never executed". | The end of the deadline alone proves nothing. A new write needs evidence, observed after the deadline, that nothing was applied. | F-03, F-09 |
| TF-07 | A read returns old state and says so. | `snapshot_lag_ms` | State with an earlier time of observation. | The read counts only if it was observed after the write had settled. | F-01, F-02 |
| TF-08 | The target's clock differs. | `clock_offset_ms` | Nothing. | Every comparison with a target timestamp includes the declared skew. An offset beyond it can mislead the caller. | C-01, C-02, C-03 |
| TF-09 | The target refuses for good. | scenario `unsupported` | A refusal code. | Not applied, if the refusal is declared definitive; otherwise unknown. | S-08, S-16 |
| TF-10 | The target accepts and works later. | `reboot` | "Accepted". | Accepted is not success. | S-09, S-17, F-08 |
| TF-11 | A stale worker writes after a newer one. | `fence` | A refusal. | Only a fence the target enforces stops a write that is already under way. Target level only until week 12. | – |

### 1.2 Broken declarations

Actraforge trusts what the target profile declares. If the declaration is false, a conclusion can be
false. The last column says what still holds.

| # | Failure | Lab fault | Wrong conclusion | What still holds | Rows |
| --- | --- | --- | --- | --- | --- |
| TF-20 | The target reports success and does nothing. | `FALSE_SUCCESS` | The attempt counts as applied, if the response class is declared to mean that. | The goal is not verified, because that needs a separate read. | B-01, B-02, B-03 |
| TF-21 | The target does not deduplicate. | `DEDUP_IGNORED` | A resend is taken to be safe and causes a second effect. | The number of sends stays within the budget. | B-05 |
| TF-22 | The target runs expired commands. | `EXPIRY_IGNORED` | An attempt counts as not applied and then runs. | Without a late arrival nothing goes wrong. | B-06, B-07 |
| TF-23 | A source declared live returns old state. | `STALE_READS` | A goal that was reached is reported as not met. | No further write is sent. | B-04 |

Probes that look for false declarations are planned for weeks 33–35.

## 2. Runtime failures

Filled in weeks 8 and 11: crashes between steps, duplicate starts, worker loss, replay, cancellation.

## 3. Agent behaviour failures

Filled in week 22: blind retry, the same intent with a new key, false success reports, ignoring an
unknown outcome, conflicting concurrent submissions, unauthorized requests.
