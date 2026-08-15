import json
import logging
import os
from datetime import timedelta

import azure.durable_functions as df
import azure.functions as func

VALID_CATEGORIES = {"travel", "meals", "supplies", "equipment", "software", "other"}
REQUIRED_FIELDS = ["employee_name", "employee_email", "amount", "category", "description", "manager_email"]
AUTO_APPROVE_THRESHOLD = 100

app = df.DFApp(http_auth_level=func.AuthLevel.ANONYMOUS)

# Azure Communication Services' free/managed-domain tier throttles bursts of
# outbound mail (HTTP 429). Email-sending activities get a retry policy so a
# transient throttle doesn't fail the whole orchestration.
EMAIL_RETRY_OPTIONS = df.RetryOptions(first_retry_interval_in_milliseconds=15000, max_number_of_attempts=6)
EMAIL_RETRY_OPTIONS.backoff_coefficient = 2


def _base_url(req: func.HttpRequest) -> str:
    hostname = os.environ.get("WEBSITE_HOSTNAME")
    if hostname:
        return f"https://{hostname}"
    return f"{req.url.split('/api/')[0]}"


def _send_email(to_address: str, subject: str, body: str) -> None:
    conn_str = os.environ.get("ACS_CONNECTION_STRING")
    sender = os.environ.get("ACS_SENDER_ADDRESS")
    if not conn_str or not sender:
        logging.warning("ACS not configured; skipping email send. Subject=%s To=%s", subject, to_address)
        return
    from azure.communication.email import EmailClient

    # retry_total=0 disables azure-core's own silent internal retries on
    # 429/5xx, which were found to block for minutes when ACS throttled us -
    # far longer than "timeout=" on the poller alone would suggest. Retries
    # are handled explicitly instead, by call_activity_with_retry above.
    client = EmailClient.from_connection_string(conn_str, retry_total=0)
    message = {
        "senderAddress": sender,
        "recipients": {"to": [{"address": to_address}]},
        "content": {"subject": subject, "plainText": body},
    }
    poller = client.begin_send(message)
    poller.result(timeout=25)


# ---------------------------------------------------------------------------
# Client function: submits a new expense and starts the orchestration
# ---------------------------------------------------------------------------
@app.route(route="expenses", methods=["POST"])
@app.durable_client_input(client_name="client")
async def submit_expense(req: func.HttpRequest, client) -> func.HttpResponse:
    try:
        expense = req.get_json()
    except ValueError:
        return func.HttpResponse("Request body must be valid JSON.", status_code=400)

    instance_id = await client.start_new("expense_orchestrator", client_input=expense)
    logging.info("Started orchestration with ID = '%s'.", instance_id)
    return client.create_check_status_response(req, instance_id)


# ---------------------------------------------------------------------------
# Client function: manager clicks/POSTs a decision for a pending expense
# ---------------------------------------------------------------------------
@app.route(route="expenses/{instanceId}/decision", methods=["GET", "POST"])
@app.durable_client_input(client_name="client")
async def manager_decision(req: func.HttpRequest, client) -> func.HttpResponse:
    instance_id = req.route_params.get("instanceId")
    decision = req.params.get("decision")
    if not decision and req.method == "POST":
        try:
            body = req.get_json()
            decision = body.get("decision")
        except ValueError:
            decision = None

    if decision not in ("approved", "rejected"):
        return func.HttpResponse(
            "Query/body must include decision=approved or decision=rejected.", status_code=400
        )

    status = await client.get_status(instance_id)
    if status is None:
        return func.HttpResponse(f"No orchestration instance found with ID '{instance_id}'.", status_code=404)

    await client.raise_event(instance_id, "ManagerDecision", decision)
    logging.info("Raised ManagerDecision='%s' for instance '%s'.", decision, instance_id)
    return func.HttpResponse(
        f"Decision '{decision}' recorded for expense {instance_id}. Thank you.",
        status_code=200,
        mimetype="text/plain",
    )


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------
@app.orchestration_trigger(context_name="context")
def expense_orchestrator(context: df.DurableOrchestrationContext):
    expense = context.get_input()

    validation = yield context.call_activity("validate_expense", expense)
    if not validation["valid"]:
        result = {
            "instanceId": context.instance_id,
            "outcome": "validation_error",
            "errors": validation["errors"],
        }
        try:
            yield context.call_activity_with_retry(
                "send_notification",
                EMAIL_RETRY_OPTIONS,
                {"expense": expense, "outcome": "validation_error", "errors": validation["errors"]},
            )
        except Exception:
            pass
        return result

    amount = float(expense["amount"])

    if amount < AUTO_APPROVE_THRESHOLD:
        outcome = "auto_approved"
    else:
        try:
            yield context.call_activity_with_retry(
                "request_manager_approval",
                EMAIL_RETRY_OPTIONS,
                {"expense": expense, "instance_id": context.instance_id},
            )
        except Exception:
            # A permanently failed notification email (e.g. an exhausted
            # retry policy against a throttled mail provider) shouldn't
            # block the underlying business process - the approval window
            # still opens even if the manager was never emailed about it.
            pass

        timeout_seconds = int(os.environ.get("MANAGER_APPROVAL_TIMEOUT_SECONDS", "90"))
        deadline = context.current_utc_datetime + timedelta(seconds=timeout_seconds)
        timeout_task = context.create_timer(deadline)
        approval_task = context.wait_for_external_event("ManagerDecision")

        winner = yield context.task_any([approval_task, timeout_task])

        if winner == approval_task:
            if not timeout_task.is_completed:
                timeout_task.cancel()
            decision = approval_task.result
            if isinstance(decision, str):
                decision = decision.strip().strip('"').lower()
            outcome = "approved" if decision == "approved" else "rejected"
        else:
            outcome = "escalated"

    try:
        yield context.call_activity_with_retry(
            "send_notification", EMAIL_RETRY_OPTIONS, {"expense": expense, "outcome": outcome}
        )
    except Exception:
        pass

    return {"instanceId": context.instance_id, "outcome": outcome, "expense": expense}


# ---------------------------------------------------------------------------
# Activities
# ---------------------------------------------------------------------------
@app.activity_trigger(input_name="expense")
def validate_expense(expense: dict) -> dict:
    errors = []
    for field in REQUIRED_FIELDS:
        if not expense.get(field) and expense.get(field) != 0:
            errors.append(f"Missing required field: {field}")

    if "category" in expense and expense.get("category") and expense["category"] not in VALID_CATEGORIES:
        errors.append(f"Invalid category '{expense['category']}'. Valid: {sorted(VALID_CATEGORIES)}")

    if "amount" in expense and expense.get("amount") is not None:
        try:
            if float(expense["amount"]) <= 0:
                errors.append("Amount must be greater than 0.")
        except (TypeError, ValueError):
            errors.append("Amount must be a number.")

    return {"valid": len(errors) == 0, "errors": errors}


@app.activity_trigger(input_name="payload")
def request_manager_approval(payload: dict) -> None:
    expense = payload["expense"]
    instance_id = payload["instance_id"]
    base_url = f"https://{os.environ.get('WEBSITE_HOSTNAME', 'localhost:7071')}"
    approve_link = f"{base_url}/api/expenses/{instance_id}/decision?decision=approved"
    reject_link = f"{base_url}/api/expenses/{instance_id}/decision?decision=rejected"

    body = (
        f"Manager approval requested.\n\n"
        f"Employee: {expense['employee_name']} ({expense['employee_email']})\n"
        f"Amount: ${expense['amount']}\n"
        f"Category: {expense['category']}\n"
        f"Description: {expense['description']}\n\n"
        f"Approve: {approve_link}\n"
        f"Reject: {reject_link}\n"
    )
    _send_email(expense["manager_email"], f"Expense approval needed: {expense['employee_name']}", body)


@app.activity_trigger(input_name="payload")
def send_notification(payload: dict) -> None:
    expense = payload["expense"]
    outcome = payload["outcome"]

    subject_map = {
        "auto_approved": "Your expense was auto-approved",
        "approved": "Your expense was approved",
        "rejected": "Your expense was rejected",
        "escalated": "Your expense was auto-approved (escalated - no manager response)",
        "validation_error": "Your expense submission had errors",
    }
    subject = subject_map.get(outcome, "Expense update")

    if outcome == "validation_error":
        errors = "\n".join(f"- {e}" for e in payload.get("errors", []))
        body = f"Hi {expense.get('employee_name', 'there')},\n\nYour expense submission could not be processed:\n{errors}\n"
    else:
        body = (
            f"Hi {expense['employee_name']},\n\n"
            f"Your expense of ${expense['amount']} for '{expense['description']}' ({expense['category']}) "
            f"has a final status of: {outcome.upper()}.\n"
        )

    recipient = expense.get("employee_email")
    if recipient:
        _send_email(recipient, subject, body)
        logging.info("Notification sent to %s: %s", recipient, subject)
    else:
        logging.warning("No employee_email on expense; skipping notification email. Subject=%s", subject)
