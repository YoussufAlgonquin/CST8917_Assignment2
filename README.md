# Compare & Contrast: Dual Implementation of an Expense Approval Workflow

**Name:** Youssuf Hichri
**Student Number:** 041278909
**Course:** CST8917 — Serverless Applications
**Project Title:** Expense Approval Workflow — Azure Durable Functions vs. Azure Logic Apps + Service Bus
**Date:** August 14, 2026

---

## Overview

This repository implements the same expense-approval business workflow twice on Azure, using two different serverless orchestration models, then compares the experience of building each one:

- **Version A** ([`version-a-durable-functions/`](version-a-durable-functions/)) — Azure Durable Functions (Python v2 programming model), code-first orchestration.
- **Version B** ([`version-b-logic-apps/`](version-b-logic-apps/)) — Azure Logic Apps (Consumption) + Azure Service Bus, visual/declarative orchestration.

Both versions were deployed to a live Azure subscription (Canada Central) and exercised against the six required test scenarios (auto-approve, manager-approve, manager-reject, timeout/escalation, missing fields, invalid category).

---

## Version A Summary — Durable Functions

**Architecture:** a single Python v2 Function App (`func-cst8917-durable-yh`) with (diagrams: [`version-a-durable-functions/architecture.md`](version-a-durable-functions/architecture.md)):

- `submit_expense` — HTTP client function that starts a new orchestration instance per expense request.
- `expense_orchestrator` — the orchestrator: calls `validate_expense`, then either auto-approves (< $100), or calls `request_manager_approval` and races `context.wait_for_external_event("ManagerDecision")` against `context.create_timer(...)` using `context.task_any(...)` — the textbook Human Interaction pattern.
- `validate_expense`, `request_manager_approval`, `send_notification` — activity functions. The two email-sending activities are called with `call_activity_with_retry` and a `RetryOptions` policy.
- `manager_decision` — HTTP endpoint (`GET`/`POST /api/expenses/{instanceId}/decision`) that simulates a manager clicking approve/reject; it calls `client.raise_event(instance_id, "ManagerDecision", decision)`.

Notifications are sent through Azure Communication Services (ACS) Email, provisioned with a free Azure-managed sending domain.

**Design decisions:**
- Auto-complete/anonymous HTTP auth was used on all endpoints to keep the `.http` test file simple; a production deployment would use function-key or Azure AD auth instead.
- The manager-approval timeout is a `local.settings`-driven value (`MANAGER_APPROVAL_TIMEOUT_SECONDS`, set to 90s in this deployment for demoable turnaround; production would use something like 3 days).
- `context.task_any([approval_task, timeout_task])` cancels the losing timer to avoid an orphaned timer artifact in history.

**Challenges:** real bugs surfaced only once the app was deployed and driven with live traffic:
1. Submitting an expense with `employee_email` missing (a validation-error case) crashed the orchestrator with a `KeyError`, because the notification activity unconditionally indexed `expense["employee_email"]`. Fixed by guarding on `expense.get("employee_email")` and skipping the send if absent.
2. Once several test emails were fired in quick succession, ACS started returning `HTTP 429 TooManyRequests`, and — surprisingly — a specific `PerSubscriptionPerHourLimitExceeded` quota once I dug into the message (a default hourly send cap on new Azure-for-Students subscriptions, not a burst limit; it clears on its own after roughly an hour). Since `call_activity` has no retry by default, the whole orchestration failed outright the first time this happened. Switching the two email activities to `call_activity_with_retry` with an exponential backoff (`RetryOptions`, 15s → 6 attempts) turned a hard failure into a transparent retry. A second, subtler issue surfaced once retries were in place: the ACS Python SDK's own `EmailClient` retries 429/5xx internally by default, and that internal retry loop was found to block for *minutes* — far longer than a `poller.result(timeout=...)` on the outside would suggest, since the timeout only bounds the polling phase, not the SDK's own retried initial request. Constructing the client with `retry_total=0` disabled that hidden internal retry, so a throttled call now fails fast (under a second) and my own explicit retry policy is the only one in play — a good reminder that a "timeout" parameter doesn't bound everything happening underneath an SDK call. I also made the two email-sending `yield`s best-effort (wrapped in `try/except`, swallowing a permanently-exhausted retry) so a mail-provider outage degrades the notification, not the whole business decision — the orchestration still completes with the correct `outcome` even if ACS is unreachable.
3. The subtlest bug: an end-to-end test where the manager "approved" an expense came back with `outcome: "rejected"`. `approval_task.result` from `wait_for_external_event` was not the clean string `"approved"` I expected — round-tripping a plain string through `raise_event`/`wait_for_external_event` produced an extra layer of quoting, so `decision == "approved"` was silently always false and the ternary's `else` branch won every time. This is exactly the kind of bug that would have shipped unnoticed if `"rejected"` weren't already the (wrong) default outcome for anything not exactly `"approved"` — my earlier "successful" reject-scenario test had not actually proven the comparison worked, only that the fallback branch produced the right-looking answer for the wrong reason. Fixed by normalizing the decision (`.strip().strip('"').lower()`) before comparing. Lesson: a test that only exercises the default/`else` branch of a comparison can pass even when the comparison itself is broken — the branch that matters most needs its own dedicated, positively-asserted test, not just the negative case.

---

## Version B Summary — Logic Apps + Service Bus

**Architecture** (diagrams: [`version-b-logic-apps/architecture.md`](version-b-logic-apps/architecture.md)):
- Service Bus **Standard** namespace (`sb-cst8917-a2-yh`) with queue `expense-requests` and topic `expense-outcomes`.
- Topic subscriptions `approved-sub`, `rejected-sub`, `escalated-sub`, each with a SQL filter (`outcome = 'approved'`, etc.) on a custom message property, with the subscriptions' default `$Default` catch-all rule removed.
- A validation/support Function App (`func-cst8917-valid-yh`) exposing `validate`, `send-email`, `decision-status`, `publish-outcome`, `expenses/{id}/decision`, and a thin `expenses` producer that drops a JSON message on the queue.
- A Consumption Logic App (`logic-cst8917-a2-yh`) triggered by the Service Bus managed connector's *"When a message is received in a queue (auto-complete)"* trigger, which parses the message, calls the validation function, branches on validity and amount, and (for amounts ≥ $100) runs an `Until` loop polling a decision-status endpoint before publishing the final outcome to the topic and emailing the employee.

**Approach chosen for the Human Interaction pattern:** Logic Apps Consumption has no native "pause and wait for an external signal with a durable timer" primitive comparable to Durable Functions. Two realistic options exist: (1) the Office 365/Outlook "send approval email" connector, which requires an interactive OAuth consent grant per user mailbox and isn't scriptable for an unattended deployment; or (2) a polling loop. I chose an `Until` loop that polls a small HTTP endpoint (backed by an Azure Table Storage row keyed by `expenseId`) every 10 seconds, tracking elapsed time in a workflow variable, and falls through to `escalated` once the elapsed counter reaches the timeout. This keeps the whole deployment non-interactive and connection-string based (no portal clicks required to authorize a connector), at the cost of a coarser response time (up to 10s of "wasted" polling latency) than Durable Functions' event-driven wake-up.

**Challenges:**
- Authoring the nested `If`/`Until`/`If` workflow definition JSON by hand, without a Designer, meant I couldn't visually validate it before deploying — I had to deploy and read the *actual* per-action run history returned by the Logic Apps management REST API to debug it, the same way I'd debug a program from stack traces.
- I initially set the auto-approve branch's outcome to `"auto_approved"` (matching Version A's internal vocabulary) — a message published with that value silently matched none of the three topic filters and simply disappeared, because Service Bus drops messages that don't match any subscription rule. There was no error, no dead-letter, nothing — I only caught it by explicitly checking each subscription's `activeMessageCount` after a test run. This was a sharper, quieter failure mode than Version A's loud `KeyError` and `TooManyRequests` exceptions.
- The same ACS throttling that hit Version A hit Version B's email actions — and the same hidden internal-SDK-retry hang was even more damaging here, because a Logic Apps HTTP action has a hard 120-second timeout. A single slow call to `/api/send-email` blew straight through it (observed: a "did not respond within the timeout limit" error at exactly 120s), which meant the *Logic App's* retry policy never even got a chance to run — it was still waiting on attempt one. The same `retry_total=0` fix used in Version A fixed this too, and now each call either succeeds or fails in under a second, letting the action-level `retryPolicy` (`exponential`, 6 counts, 15s→2min) actually do its job. I addressed the throttling declaratively with that per-action `retryPolicy` on the two HTTP email actions, and made sure the `Until` loop's `runAfter` accepted the manager-notification email's `Failed`/`Skipped` states too — otherwise a throttled notification email would have permanently blocked the approval-wait step, which is worse than a merely-late notification.

---

## Comparison Analysis

**Development Experience.** Version A was faster to build and, more importantly, faster to get *correct*. Writing the orchestrator as ordinary (if generator-based) Python meant I could reason about control flow the way I reason about any program — `if/else`, a loop, a `try` — and the two bugs I hit (the `KeyError`, the retry gap) were both classic programming mistakes I could fix with a one-line diff and redeploy. Version B's workflow is JSON describing a graph of actions connected by `runAfter` edges; without the Designer canvas (not available to me in this environment) I was authoring that graph blind and validating it only by deploying and reading run history. The Logic App was still buildable and, once running, entirely functional — but every iteration cycle was a full redeploy-and-observe loop rather than a local `python -m py_compile` sanity check. I trusted Version A's correctness sooner and with less external verification.

**Testability.** Version A can run and be debugged entirely on a laptop with `func start` and the Azurite storage emulator — orchestrations, activities, and timers all execute locally, and `test-durable.http` exercises the real HTTP surface with no Azure dependency. Version B cannot be meaningfully tested locally: the Logic App itself only runs once deployed to Azure (there is no Logic Apps Consumption local runtime comparable to Azurite), so `test-expense.http` only drives the Function App endpoints directly; the workflow's own logic is only observable through the deployed run history. Automated tests are realistic for Version A's activities and orchestrator replay behavior using the `durable-functions` testing utilities; for Version B, the only automatable layer is the plain HTTP Functions the workflow calls, not the workflow graph itself.

**Error Handling.** Both hit the identical real-world failure — ACS Email rate-limiting — and both could be made resilient, but the mechanisms felt different in character. Durable Functions' `RetryOptions` is a first-class object passed at the call site (`call_activity_with_retry`), so the retry policy lives next to the business logic that needs it and is inspectable/testable like any other Python value. Logic Apps' `retryPolicy` is a per-action JSON property, declarative and consistent across every action type (HTTP, ApiConnection, etc.) without extra code, but it's scattered across the workflow definition rather than centralized, and there's no equivalent to wrapping a whole multi-step transaction in one retry the way a Durable Functions sub-orchestration could be retried as a unit.

**Human Interaction Pattern.** This was the sharpest contrast. `context.wait_for_external_event` plus `context.create_timer` inside `task_any` is *exactly* the primitive this scenario calls for: the orchestration truly sleeps (consuming no compute) until either the event or the timer fires, and the durable timer is a first-class, checkpointed part of orchestration history. Logic Apps has nothing equivalent in Consumption tier without an interactive OAuth connector, so I approximated it with a polling `Until` loop against a Table-Storage-backed mailbox — functionally correct, but it is genuinely a different mechanism (busy-waiting on a schedule) rather than a true wake-on-event, and it needed extra plumbing (a status-polling Function endpoint) that Version A didn't need at all.

**Observability.** Azure recorded a complete, inspectable execution history for both, but the *shape* of that history differed. Durable Functions' orchestration status endpoint (`?showHistory=true`) gave me a flat, chronological event log (`ExecutionStarted`, `TaskScheduled`, `TaskCompleted`/`TaskFailed`, `TimerCreated`/`TimerFired`, `EventRaised`) that read like a stack trace once I knew what I was looking for — this is precisely how I diagnosed both Version A bugs. The Logic Apps run/action REST API gave me a per-action status list (`Succeeded`/`Failed`/`Skipped`/`Running`, with an HTTP status `code` on each), which is closer to a build pipeline's step-by-step view; it was excellent for confirming *which* action failed, but Azure Portal's visual run diagram (condition branch highlighting, "why did this action skip") is what this format is really designed for, and I only had the raw JSON view.

**Cost.** Using Azure's published Consumption/Standard list pricing as the baseline (assumptions stated below; see the [Azure Pricing Calculator](https://azure.microsoft.com/pricing/calculator/)):

- *~100 expenses/day:* Version A stays inside the Functions Consumption free grant (1M executions + 400,000 GB-s/month) — every expense costs roughly 8–10 function executions (orchestrator replays + activities + timer), ~30,000/month total, plus a few thousand Azure Storage transactions for the Durable Task Hub — effectively **under $1–2/month** in compute, plus a fraction of a dollar in ACS email sends. Version B is dominated by Service Bus **Standard**'s fixed namespace charge (~$10/month base, regardless of volume, because Basic tier doesn't support topics) plus Logic Apps Consumption's **$0.000125 per action** — at roughly 20–25 actions per run (parse, validate, 2–4 loop iterations, publish, email), 100/day is ~2,500 actions/day ≈ 75,000/month ≈ **$9–10/month** in actions, so **≈$19–20/month total** — an order of magnitude more than Version A at this volume, almost entirely due to Service Bus Standard's fixed cost.
- *~10,000 expenses/day:* Version A scales mostly linearly and cheaply — ~300,000 executions/month is still near the free tier, so compute stays in the **$5–15/month** range even with the extra GB-s. Version B scales *much* worse: ~250,000 actions/day ≈ 7.5M actions/month × $0.000125 ≈ **~$935/month** for Logic App actions alone (Service Bus stays near its base charge since 10k/day is well inside the included operation quota). At this volume, the per-action Consumption pricing model becomes the dominant, and dominating, cost driver.

This was the single most surprising, concrete finding of the whole comparison: Logic Apps Consumption is attractively cheap for low-volume, occasional workflows, but its linear per-action pricing does not scale gracefully to high message volumes the way Functions' bulk-execution and generous free grant do.

---

## Recommendation

For a production expense-approval system, I would build it on **Azure Durable Functions**. The Human Interaction pattern this workflow needs — wait for a human, but time out safely — is precisely what durable timers and external events were designed for, and I trust code I can unit-test, replay-debug, and run entirely offline more than a workflow graph I can only validate by deploying it. The real bugs I hit in Version A — including a subtle one where a manager's "approved" decision silently defaulted to "rejected" — were fixed with the same tools I'd use for any Python bug; the one silent bug in Version B (a topic-filter mismatch that dropped a message with zero errors anywhere) is the kind of failure that is much easier to miss in production. Cost reinforces the same conclusion at scale: Logic Apps' per-action billing becomes materially expensive once volume passes a few thousand runs a day, while Functions' execution-based pricing and generous free grant keep growing gracefully.

I would still reach for Logic Apps when the actual requirement is different from this assignment's: wiring together several first-party SaaS/enterprise connectors (Office 365, Salesforce, SAP, Dynamics) where a declarative, low-code integration — reviewable by a business analyst, not just a developer — is more valuable than raw code control, and where volume is genuinely low and bursty rather than high-throughput. For a workflow whose core value is *business logic and reliable timing*, not *connector plumbing*, Durable Functions is the better foundation.

---

## References

- Microsoft Learn — [Durable Functions overview](https://learn.microsoft.com/azure/azure-functions/durable/durable-functions-overview)
- Microsoft Learn — [Human interaction and timeouts in Durable Functions](https://learn.microsoft.com/azure/azure-functions/durable/durable-functions-phone-verification)
- Microsoft Learn — [Durable Functions Python API reference (RetryOptions, task_any)](https://learn.microsoft.com/python/api/azure-functions-durable/azure.durable_functions)
- Microsoft Learn — [Connect to Azure Service Bus from Logic Apps](https://learn.microsoft.com/azure/connectors/connectors-create-api-servicebus)
- Microsoft Learn — [Logic Apps pricing model (Consumption)](https://learn.microsoft.com/azure/logic-apps/logic-apps-pricing)
- Microsoft Learn — [Service Bus topic filters and subscriptions](https://learn.microsoft.com/azure/service-bus-messaging/topic-filters)
- Microsoft Learn — [Azure Communication Services Email overview](https://learn.microsoft.com/azure/communication-services/concepts/email/email-overview)
- Azure Pricing Calculator — <https://azure.microsoft.com/pricing/calculator/>
- Azure Functions pricing — <https://azure.microsoft.com/pricing/details/functions/>
- Azure Service Bus pricing — <https://azure.microsoft.com/pricing/details/service-bus/>

---

## AI Disclosure

This project was built with Claude (Anthropic) as an AI pair-programmer/agent, used under the course's permitted-with-disclosure policy. Specifically, AI assistance was used to:

- Scaffold for both Function Apps (`function_app.py` in both versions), the Durable Functions orchestrator/activity code, and the Logic App workflow definition JSON.
- Diagnose and fix bugs found while testing the deployed system (the `KeyError` on missing `employee_email`, the ACS hourly-quota throttling and retry-policy fixes, the hidden SDK-internal-retry hang fixed with `retry_total=0`, the double-quoted external-event value that silently defaulted every approval to "rejected", the `auto_approved`/`approved` topic-filter mismatch).
- Draft this README, including the comparison analysis and recommendation — grounded in the actual deployment/debugging experience captured during the build, not written speculatively before the systems existed.

All architecture decisions, the choice between the two Human Interaction pattern approaches, and the final recommendation were reviewed and are represented here as genuinely observed outcomes from the deployed systems, not fabricated results.
