import json
import logging
import os
import uuid
from datetime import datetime, timezone

import azure.functions as func

VALID_CATEGORIES = {"travel", "meals", "supplies", "equipment", "software", "other"}
REQUIRED_FIELDS = ["employee_name", "employee_email", "amount", "category", "description", "manager_email"]

app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)


# ---------------------------------------------------------------------------
# Producer: accepts an expense over HTTP and drops it on the Service Bus
# queue that the Logic App is triggered from. A thin front door only -
# all orchestration logic lives in the Logic App / validation function.
# ---------------------------------------------------------------------------
@app.route(route="expenses", methods=["POST"])
@app.service_bus_queue_output(arg_name="msg", queue_name="expense-requests", connection="ServiceBusConnection")
def submit_expense(req: func.HttpRequest, msg: func.Out[str]) -> func.HttpResponse:
    try:
        expense = req.get_json()
    except ValueError:
        return func.HttpResponse("Request body must be valid JSON.", status_code=400)

    expense["expenseId"] = str(uuid.uuid4())
    msg.set(json.dumps(expense))
    logging.info("Queued expense %s onto expense-requests.", expense["expenseId"])
    return func.HttpResponse(
        json.dumps({"expenseId": expense["expenseId"], "status": "queued"}),
        status_code=202,
        mimetype="application/json",
    )


# ---------------------------------------------------------------------------
# Validation: called by the Logic App as an HTTP action
# ---------------------------------------------------------------------------
@app.route(route="validate", methods=["POST"])
def validate_expense_http(req: func.HttpRequest) -> func.HttpResponse:
    try:
        expense = req.get_json()
    except ValueError:
        return func.HttpResponse(
            json.dumps({"valid": False, "errors": ["Request body must be valid JSON."]}),
            status_code=200,
            mimetype="application/json",
        )

    errors = []
    for field in REQUIRED_FIELDS:
        if not expense.get(field) and expense.get(field) != 0:
            errors.append(f"Missing required field: {field}")

    if expense.get("category") and expense["category"] not in VALID_CATEGORIES:
        errors.append(f"Invalid category '{expense['category']}'. Valid: {sorted(VALID_CATEGORIES)}")

    if expense.get("amount") is not None:
        try:
            if float(expense["amount"]) <= 0:
                errors.append("Amount must be greater than 0.")
        except (TypeError, ValueError):
            errors.append("Amount must be a number.")

    return func.HttpResponse(
        json.dumps({"valid": len(errors) == 0, "errors": errors}),
        status_code=200,
        mimetype="application/json",
    )


# ---------------------------------------------------------------------------
# Manager decision mailbox: writes to Table Storage; the Logic App's Until
# loop polls this table by expenseId to simulate waiting for a human.
# ---------------------------------------------------------------------------
@app.route(route="expenses/{expenseId}/decision", methods=["GET", "POST"])
def manager_decision(req: func.HttpRequest) -> func.HttpResponse:
    expense_id = req.route_params.get("expenseId")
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

    from azure.data.tables import TableServiceClient, UpdateMode

    conn_str = os.environ["TABLE_STORAGE_CONNECTION_STRING"]
    table_service = TableServiceClient.from_connection_string(conn_str)
    table_client = table_service.create_table_if_not_exists("ManagerDecisions")
    entity = {
        "PartitionKey": "decision",
        "RowKey": expense_id,
        "Decision": decision,
        "DecidedAtUtc": datetime.now(timezone.utc).isoformat(),
    }
    table_client.upsert_entity(entity, mode=UpdateMode.REPLACE)

    logging.info("Recorded decision '%s' for expense '%s'.", decision, expense_id)
    return func.HttpResponse(
        f"Decision '{decision}' recorded for expense {expense_id}. Thank you.",
        status_code=200,
        mimetype="text/plain",
    )


# ---------------------------------------------------------------------------
# Email sender: a thin HTTP wrapper around Azure Communication Services so
# the Logic App can send mail with a plain HTTP action instead of an
# OAuth-based connector.
# ---------------------------------------------------------------------------
@app.route(route="send-email", methods=["POST"])
def send_email_http(req: func.HttpRequest) -> func.HttpResponse:
    try:
        payload = req.get_json()
        to_address = payload["to"]
        subject = payload["subject"]
        body = payload["body"]
    except (ValueError, KeyError):
        return func.HttpResponse(
            json.dumps({"sent": False, "error": "Body must be JSON with 'to', 'subject', 'body'."}),
            status_code=400,
            mimetype="application/json",
        )

    conn_str = os.environ.get("ACS_CONNECTION_STRING")
    sender = os.environ.get("ACS_SENDER_ADDRESS")
    if not conn_str or not sender:
        logging.warning("ACS not configured; skipping email send. Subject=%s To=%s", subject, to_address)
        return func.HttpResponse(json.dumps({"sent": False, "error": "ACS not configured"}), status_code=200, mimetype="application/json")

    from azure.communication.email import EmailClient
    from azure.core.exceptions import HttpResponseError

    # retry_total=0 disables azure-core's own silent internal retries on
    # 429/5xx, which were found to block for minutes when ACS throttled us -
    # far longer than "timeout=" on the poller alone would suggest.
    client = EmailClient.from_connection_string(conn_str, retry_total=0)
    message = {
        "senderAddress": sender,
        "recipients": {"to": [{"address": to_address}]},
        "content": {"subject": subject, "plainText": body},
    }

    # A single bounded attempt keeps this well under the Logic App HTTP
    # action's 120s timeout; the Logic App's own retryPolicy is what
    # actually absorbs throttling over time, by calling this endpoint
    # again a few minutes later rather than us looping in-process.
    try:
        poller = client.begin_send(message)
        result = poller.result(timeout=15)
        logging.info("Email sent to %s: %s", to_address, subject)
        return func.HttpResponse(
            json.dumps({"sent": True, "id": result.get("id")}), status_code=200, mimetype="application/json"
        )
    except HttpResponseError as exc:
        logging.error("Email send failed: %s", exc)
        return func.HttpResponse(
            json.dumps({"sent": False, "error": str(exc)}), status_code=502, mimetype="application/json"
        )
    except TimeoutError:
        logging.error("Email send timed out waiting on ACS.")
        return func.HttpResponse(
            json.dumps({"sent": False, "error": "ACS send timed out"}), status_code=504, mimetype="application/json"
        )


# ---------------------------------------------------------------------------
# Decision status: the Logic App's Until loop polls this instead of using
# the Table Storage connector directly, so a "not decided yet" state is a
# normal 200 response rather than a 404 the workflow has to catch.
# ---------------------------------------------------------------------------
@app.route(route="expenses/{expenseId}/decision-status", methods=["GET"])
def get_decision_status(req: func.HttpRequest) -> func.HttpResponse:
    expense_id = req.route_params.get("expenseId")

    from azure.core.exceptions import ResourceNotFoundError
    from azure.data.tables import TableServiceClient

    conn_str = os.environ["TABLE_STORAGE_CONNECTION_STRING"]
    table_service = TableServiceClient.from_connection_string(conn_str)
    table_client = table_service.create_table_if_not_exists("ManagerDecisions")
    try:
        entity = table_client.get_entity(partition_key="decision", row_key=expense_id)
        return func.HttpResponse(
            json.dumps({"found": True, "decision": entity["Decision"]}), status_code=200, mimetype="application/json"
        )
    except ResourceNotFoundError:
        return func.HttpResponse(
            json.dumps({"found": False, "decision": None}), status_code=200, mimetype="application/json"
        )


# ---------------------------------------------------------------------------
# Outcome publisher: sends the final expense outcome onto the Service Bus
# topic with an 'outcome' application property, which is what the three
# filtered subscriptions (approved/rejected/escalated) match on.
# ---------------------------------------------------------------------------
@app.route(route="publish-outcome", methods=["POST"])
def publish_outcome(req: func.HttpRequest) -> func.HttpResponse:
    try:
        payload = req.get_json()
        expense = payload["expense"]
        outcome = payload["outcome"]
    except (ValueError, KeyError):
        return func.HttpResponse(
            json.dumps({"published": False, "error": "Body must be JSON with 'expense' and 'outcome'."}),
            status_code=400,
            mimetype="application/json",
        )

    from azure.servicebus import ServiceBusClient, ServiceBusMessage

    conn_str = os.environ["ServiceBusConnection"]
    message = ServiceBusMessage(json.dumps({"expense": expense, "outcome": outcome}), application_properties={"outcome": outcome})
    with ServiceBusClient.from_connection_string(conn_str) as client:
        with client.get_topic_sender(topic_name="expense-outcomes") as sender:
            sender.send_messages(message)

    logging.info("Published outcome '%s' for expense %s to expense-outcomes topic.", outcome, expense.get("expenseId"))
    return func.HttpResponse(json.dumps({"published": True}), status_code=200, mimetype="application/json")
