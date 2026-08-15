# Version A Architecture — Azure Durable Functions

## Components

Everything below lives in a single Python v2 Function App, `func-cst8917-durable-yh` (Consumption plan, Canada Central), backed by storage account `stcst8917dfyh` (used both as `AzureWebJobsStorage` and as the Durable Task Hub's state store) and Azure Communication Services Email (`acs-cst8917-a2-yh`, Azure-managed sending domain) for notifications.

```mermaid
flowchart TB
    Client(["Client / test-durable.http"])
    Manager(["Manager\n(clicks approve/reject link)"])

    subgraph FA["Function App: func-cst8917-durable-yh (Consumption, Python v2)"]
        Submit["submit_expense\nHTTP trigger POST /api/expenses"]
        Decision["manager_decision\nHTTP trigger GET/POST\n/api/expenses/{id}/decision"]
        Orchestrator(("expense_orchestrator\norchestrator function"))
        Validate["validate_expense\nactivity"]
        RequestApproval["request_manager_approval\nactivity"]
        Notify["send_notification\nactivity"]
    end

    TaskHub[("Durable Task Hub\n(ExpenseApprovalHub)\nStorage: stcst8917dfyh")]
    ACS[["Azure Communication Services\nEmail (Azure-managed domain)"]]
    AppInsights[("Application Insights")]

    Client -- "POST expense JSON" --> Submit
    Submit -- "client.start_new(...)" --> Orchestrator
    Orchestrator <-- "checkpoints every await" --> TaskHub
    Orchestrator -- "yield call_activity" --> Validate
    Orchestrator -- "yield call_activity_with_retry" --> RequestApproval
    Orchestrator -- "yield call_activity_with_retry" --> Notify
    RequestApproval -- "email manager" --> ACS
    Notify -- "email employee" --> ACS
    ACS -. "approve/reject link" .-> Manager
    Manager -- "GET/POST decision=approved|rejected" --> Decision
    Decision -- "client.raise_event('ManagerDecision')" --> Orchestrator
    FA -.-> AppInsights
```

## Orchestration sequence (the Human Interaction pattern)

`context.wait_for_external_event("ManagerDecision")` and `context.create_timer(deadline)` are raced with `context.task_any([...])`. Whichever completes first — the manager's decision or the durable timer — decides the outcome; the loser is cancelled so no orphaned timer is left in history. This is the core mechanism graded for Part 1.

```mermaid
sequenceDiagram
    participant C as Client
    participant O as expense_orchestrator
    participant V as validate_expense
    participant R as request_manager_approval
    participant M as Manager (external)
    participant T as Durable Timer
    participant N as send_notification

    C->>O: start_new(expense)
    O->>V: call_activity(expense)
    V-->>O: {valid, errors}

    alt invalid
        O->>N: send_notification(validation_error)
        O-->>C: outcome = validation_error
    else amount < $100
        O->>N: send_notification(auto_approved)
        O-->>C: outcome = auto_approved
    else amount >= $100
        O->>R: call_activity_with_retry(request_manager_approval)
        R->>M: email with approve/reject links
        O->>T: create_timer(now + 90s)
        O->>O: wait_for_external_event("ManagerDecision")
        par race via task_any
            M->>O: raise_event("ManagerDecision", decision)
        and
            T-->>O: timer fires after 90s
        end
        alt event won the race
            O->>T: cancel()
            O->>N: send_notification(approved | rejected)
            O-->>C: outcome = approved | rejected
        else timer won the race
            O->>N: send_notification(escalated)
            O-->>C: outcome = escalated
        end
    end
```

## Notes

- All HTTP endpoints use anonymous auth to keep `test-durable.http` simple; production would use function-key or Azure AD auth (see [README.md](../README.md#version-a-summary--durable-functions) for the full design-decision list).
- `MANAGER_APPROVAL_TIMEOUT_SECONDS` (90s in this deployment) is an app setting — production would set this to something like 3 days.
- Full build/debug narrative, including the three real bugs found while testing the deployed system, is in the root [README.md](../README.md#version-a-summary--durable-functions).
