# Version B Architecture — Azure Logic Apps + Service Bus

## Components

```mermaid
flowchart TB
    Client(["Client / test-expense.http"])
    Manager(["Manager\n(clicks approve/reject link)"])
    Employee(["Employee\n(receives outcome email)"])

    subgraph FA["Function App: func-cst8917-valid-yh (Consumption, Python)"]
        Submit["submit_expense\nPOST /api/expenses\n(HTTP -> SB queue output binding)"]
        Validate["validate_expense_http\nPOST /api/validate"]
        SendEmail["send_email_http\nPOST /api/send-email"]
        Decision["manager_decision\nGET/POST /api/expenses/{id}/decision"]
        Status["get_decision_status\nGET /api/expenses/{id}/decision-status"]
        Publish["publish_outcome\nPOST /api/publish-outcome"]
    end

    Table[("Table Storage\nManagerDecisions\n(stcst8917fbyh)")]

    subgraph SB["Service Bus namespace: sb-cst8917-a2-yh (Standard)"]
        Queue[["Queue: expense-requests"]]
        Topic{{"Topic: expense-outcomes"}}
        SubA["Subscription: approved-sub\nSQL filter: outcome = 'approved'"]
        SubR["Subscription: rejected-sub\nSQL filter: outcome = 'rejected'"]
        SubE["Subscription: escalated-sub\nSQL filter: outcome = 'escalated'"]
    end

    LA(["Logic App: logic-cst8917-a2-yh\n(Consumption)"])
    ACS[["Azure Communication Services\nEmail (Azure-managed domain)"]]

    Client -- "POST expense JSON" --> Submit
    Submit -- "generates expenseId,\nenqueues message" --> Queue
    Queue -- "SB managed connector trigger\n(peek every 15s)" --> LA
    LA -- "POST expense JSON" --> Validate
    LA -- "POST to/subject/body" --> SendEmail
    LA -- "GET decision-status\n(Until loop, every 10s)" --> Status
    Status -- "read by expenseId" --> Table
    Manager -- "GET/POST decision=approved|rejected" --> Decision
    Decision -- "upsert by expenseId" --> Table
    SendEmail -- "email manager / employee" --> ACS
    ACS -. "approve/reject link" .-> Manager
    ACS -. "final outcome email" .-> Employee
    LA -- "POST expense + outcome" --> Publish
    Publish -- "send with 'outcome' property" --> Topic
    Topic --> SubA
    Topic --> SubR
    Topic --> SubE
```

## Workflow logic (`logicapp/workflow-definition.json`)

Logic Apps Consumption has no native "pause and wait for an external signal with a durable timer" primitive. The `Until` loop below — polling a Table-Storage-backed mailbox every 10 seconds via the `get_decision_status` function — is the reasonable substitute chosen for this assignment; see the root [README.md](../README.md#version-b-summary--logic-apps--service-bus) for why the alternative (an Office 365/Outlook approval connector) was rejected — it needs interactive OAuth consent per mailbox and can't be deployed unattended.

```mermaid
flowchart TD
    Trigger(["Trigger: When a message is received\nin queue expense-requests (auto-complete)"])
    Parse["Parse_expense_JSON"]
    InitVars["Initialize outcome / decisionStatus / elapsed"]
    CallValidate["Call_Validate_Function"]
    ParseValidation["Parse_validation_result"]
    IsValid{"Condition_Is_Valid\nvalid == true?"}

    IsValid -- "false" --> HasEmail{"employee_email\npresent?"}
    HasEmail -- "yes" --> SendValidationError["Send_Validation_Error_Email"]
    HasEmail -- "no" --> NoOp1(["no-op\n(nothing to notify)"])

    IsValid -- "true" --> AutoApprove{"Condition_Auto_Approve\namount < $100?"}
    AutoApprove -- "yes" --> SetApproved["Set outcome = approved"]
    AutoApprove -- "no" --> SendApprovalEmail["Send_Manager_Approval_Email\n(retryPolicy: exponential, 6x, 15s->2m)"]

    SendApprovalEmail --> UntilLoop
    subgraph UntilLoop["Until_Wait_For_Manager_Decision\n(exits when decisionStatus != pending OR elapsed >= 90s)"]
        direction TB
        Delay["Delay_Poll_Interval (10s)"] --> Increment["Increment_Elapsed (+10)"]
        Increment --> GetStatus["Get_Decision_Status"]
        GetStatus --> ParseStatus["Parse_Decision_Status"]
        ParseStatus --> Found{"found == true?"}
        Found -- "yes" --> SetDecision["Set decisionStatus = decision"]
        Found -- "no" --> LoopBack(["loop again"])
    end

    UntilLoop --> TimedOut{"Condition_Timed_Out\ndecisionStatus == pending?"}
    TimedOut -- "yes" --> SetEscalated["Set outcome = escalated"]
    TimedOut -- "no" --> SetFromDecision["Set outcome = decisionStatus\n(approved | rejected)"]

    SetApproved --> PublishOutcome["Publish_Outcome_To_Topic"]
    SetEscalated --> PublishOutcome
    SetFromDecision --> PublishOutcome
    PublishOutcome --> SendFinalEmail["Send_Employee_Final_Email\n(retryPolicy: exponential, 6x, 15s->2m)"]

    Trigger --> Parse --> InitVars --> CallValidate --> ParseValidation --> IsValid
```

## Notes

- The `Send_Manager_Approval_Email` and `Send_Employee_Final_Email` HTTP actions carry a `retryPolicy` (exponential, 6 attempts, 15s → 2m) to absorb ACS Email throttling — see the README for the exact incident (a 120s Logic Apps HTTP-action timeout colliding with a hung ACS SDK retry) that made this necessary.
- `Until_Wait_For_Manager_Decision`'s `runAfter` accepts `Send_Manager_Approval_Email`'s `Failed`/`Skipped`/`TimedOut` states, not just `Succeeded` — a throttled notification email must not permanently block the approval-wait step.
- A message published with an `outcome` value that doesn't match any of the three SQL filters is silently dropped by Service Bus (no error, no dead-letter) — this was one of the debugging findings called out in the [README](../README.md#version-b-summary--logic-apps--service-bus).
