import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import boto3
import pydantic
from aws_lambda_powertools.event_handler.api_gateway import APIGatewayHttpResolver, Response
from aws_lambda_powertools.utilities.typing import LambdaContext
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError
from chat_api_errors import (
    ChatAPIError,
    DynamoDBError,
    EventBridgeError,
    ForbiddenError,
    RateLimitedError,
    SessionCreationError,
    SessionNotFoundError,
    ValidationError,
    create_error_body,
)
from chat_contracts.models import FeedbackRequest, MessageRequest, UserQuery

dynamodb = boto3.client("dynamodb")
session_table_name = os.environ["SESSIONS_TABLE_NAME"]
message_table_name = os.environ["MESSAGES_TABLE_NAME"]
# Per-user send limits (see check_message_rate_limit). The table is optional so
# a stack without it (or a test) simply runs unlimited.
rate_limit_table_name = os.environ.get("RATE_LIMIT_TABLE_NAME", "")
RATE_LIMITS = (
    ("minute", 60, int(os.environ.get("MESSAGES_PER_MINUTE", "8"))),
    ("hour", 3600, int(os.environ.get("MESSAGES_PER_HOUR", "60"))),
)
eventbridge = boto3.client("events")

# CORS is enforced by the HTTP API's corsPreflight (the allowedOrigins CDK
# context); headers set here would be ignored.
app = APIGatewayHttpResolver()

logger = logging.getLogger()
logger.setLevel(logging._nameToLevel.get(os.environ.get("LOG_LEVEL", "INFO"), logging.INFO))


def _json_default(value: Any) -> Any:
    # boto3's TypeDeserializer hands back Decimal for any DDB number; json.dumps
    # rejects it. Whole values become int, fractions become float.
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def create_api_response(status_code: int, body: dict[str, Any]) -> dict[str, Any]:
    """Create a standardized API response."""
    return {
        "statusCode": status_code,
        "body": json.dumps(body, default=_json_default),
        "isBase64Encoded": False,
        "headers": {
            "Content-Type": "application/json",
        },
    }


def create_json_response(status_code: int, body: dict[str, Any]) -> Response:
    """Return a real HTTP response instead of an envelope dict.

    ``create_api_response`` builds a ``{statusCode, body}`` dict. When a route
    handler returns a plain dict the Powertools resolver serializes that whole
    dict as the response body, so the caller receives the payload as a
    JSON-escaped string under ``body`` and has to parse it twice — and every
    error comes back as HTTP 200. Returning a ``Response`` makes the status code
    and the JSON body real, so ``403``/``404`` reach the client as themselves.

    Used by the ``/admin/chunks`` routes only; the other routes (and their
    frontend parsers) still expect the legacy envelope.
    """
    return Response(
        status_code=status_code,
        content_type="application/json",
        body=json.dumps(body, default=_json_default),
    )


def create_error_response(
    error: ChatAPIError, extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Create a standardized error response."""
    return create_api_response(error.status_code, error.to_response(extra))


def emit_message_event(
    session_id: str,
    query: str,
    query_id: str,
    persona: str | None = None,
):
    """Emit an EventBridge event to trigger chat message processing."""
    event = UserQuery(
        query=query,
        query_id=query_id,
        session_id=session_id,
        persona=persona,
    )
    logger.info(f"Emitting event: {event}")

    try:
        response = eventbridge.put_events(
            Entries=[
                {
                    "Source": "wisconsin-dor.chat-api",
                    "DetailType": "ChatMessageReceived",
                    "Detail": event.model_dump_json(),
                    "EventBusName": "default",
                }
            ]
        )
        logger.info(f"EventBridge response: {response}")

    except Exception as e:
        logger.error(f"Failed to emit EventBridge event: {e}")
        raise EventBridgeError(details={"original_error": str(e)}) from e

    if response["FailedEntryCount"] > 0:
        logger.error(f"Failed to emit event: {response['Entries']}")
        raise EventBridgeError(details={"response": response})


def write_pending_message(session_id: str, query_id: str, query: str) -> None:
    """Persist a pending row (query text, empty answer) synchronously.

    Written before the EventBridge handoff so a page reload immediately after
    send can restore the in-flight query and poll for the answer. The async
    worker (agentic_retrieval) overwrites this row (full-item put_item, same
    queryId) once the answer is ready. Best-effort: a failure here is logged
    but not raised, since the worker still writes the final row.
    """
    try:
        dynamodb.put_item(
            TableName=message_table_name,
            Item={
                "queryId": {"S": query_id},
                "sessionId": {"S": session_id},
                "gsi1pk": {"S": "ALL"},
                "timestamp": {"S": datetime.now(UTC).isoformat()},
                "query": {"S": query},
                "answer": {"S": ""},
            },
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Failed to write pending message {query_id}: {e}")


def require_session_owner(session_id: str) -> None:
    """The session must exist AND belong to the caller (the JWT ``sub``).

    A session owned by someone else is reported exactly like a missing one
    (404), so a guessed or leaked session id reveals nothing. Sessions from
    before ownership was recorded (no ``userId``) belong to no one.
    """
    user_id = get_user_id_from_jwt()
    try:
        response = dynamodb.get_item(
            TableName=session_table_name, Key={"sessionId": {"S": session_id}}
        )
    except Exception as e:
        logger.error(f"Error checking session ownership: {e}")
        raise DynamoDBError("get_item", details={"session_id": session_id, "error": str(e)}) from e

    item = response.get("Item")
    if not item or item.get("userId", {}).get("S") != user_id:
        if item:
            logger.warning(f"Session {session_id} requested by a user who does not own it")
        raise SessionNotFoundError(session_id)


def check_message_rate_limit(user_id: str, now: float | None = None) -> None:
    """Count this message against the caller's per-minute and per-hour limits.

    The API Gateway throttle is a ceiling for all users together; this is the
    per-user bound on Bedrock spend. Fixed windows, one atomic conditional
    counter per window in the rate-limit table, expired by DynamoDB TTL.
    Real peaks (2026-09) were 4 / minute and 19 / hour for the busiest user.
    Fails open: a DynamoDB error never blocks a message.
    """
    if not rate_limit_table_name:
        return
    now = time.time() if now is None else now
    for window, seconds, limit in RATE_LIMITS:
        bucket = int(now // seconds)
        try:
            dynamodb.update_item(
                TableName=rate_limit_table_name,
                Key={"key": {"S": f"{user_id}#{window}#{bucket}"}},
                UpdateExpression="ADD #n :one SET expiresAt = :exp",
                ConditionExpression="attribute_not_exists(#n) OR #n < :limit",
                ExpressionAttributeNames={"#n": "count"},
                ExpressionAttributeValues={
                    ":one": {"N": "1"},
                    ":limit": {"N": str(limit)},
                    ":exp": {"N": str((bucket + 1) * seconds + 60)},
                },
            )
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                logger.warning(f"Rate limit hit for user {user_id} ({window}, limit {limit})")
                raise RateLimitedError(window, int((bucket + 1) * seconds - now) + 1) from e
            logger.error(f"Rate limit check failed open: {e}")
            return
        except Exception as e:  # noqa: BLE001
            logger.error(f"Rate limit check failed open: {e}")
            return


def validate_message_request(body: dict[str, Any]) -> MessageRequest:
    """Validate the message request body and return the MessageRequest."""
    if not body:
        raise ValidationError(reason="Missing request body.")

    try:
        message_request = MessageRequest(**body)
        return message_request
    except pydantic.ValidationError as e:
        logger.error(f"Validation error in message request: {e}")
        reason = ""
        for error in e.errors():
            if "loc" in error and isinstance(error["loc"], tuple) and len(error["loc"]) > 0:
                field = error["loc"][0]
                reason += f"{field}: {error['msg']}; "

        raise ValidationError(reason=reason.strip()) from e
    except Exception as e:
        raise ValidationError() from e


def validate_feedback_request(body: dict[str, Any]) -> FeedbackRequest:
    """Validate the feedback request body and return the FeedbackRequest."""
    if not body:
        raise ValidationError(reason="Missing request body.")

    try:
        feedback_request = FeedbackRequest(**body)
        return feedback_request
    except pydantic.ValidationError as e:
        logger.error(f"Validation error in feedback request: {e}")
        reason = ""
        for error in e.errors():
            if "loc" in error and isinstance(error["loc"], tuple) and len(error["loc"]) > 0:
                field = error["loc"][0]
                reason += f"{field}: {error['msg']}; "
        raise ValidationError(reason=reason.strip()) from e
    except Exception as e:
        raise ValidationError() from e


def get_user_id_from_jwt() -> str:
    """Extract userId from Cognito JWT in request context."""
    try:
        claims = app.current_event.request_context.authorizer.jwt_claim
        user_id = claims.get("sub")
        if not user_id:
            raise ValidationError(reason="Missing user ID in JWT claims")
        return user_id
    except Exception as e:
        logger.error(f"Failed to extract user ID from JWT: {e}")
        raise ValidationError(reason="Invalid authentication token") from e


def get_email_from_jwt() -> str | None:
    """Extract email from Cognito JWT claims (best-effort)."""
    try:
        claims = app.current_event.request_context.authorizer.jwt_claim
        return claims.get("email")
    except Exception:
        return None


def require_admin() -> None:
    """Raise 403 if the caller is not in the Admins Cognito group."""
    try:
        claims = app.current_event.request_context.authorizer.jwt_claim
        groups = claims.get("cognito:groups", [])
        if "Admins" not in groups:
            raise ForbiddenError()
    except ForbiddenError:
        raise
    except Exception as e:
        logger.error(f"Failed to check admin group membership: {e}")
        raise ForbiddenError() from e


def create_session(user_id: str, email: str | None = None) -> str:
    """Create a new chat session; return the session ID."""
    session_id = str(uuid.uuid4())
    now = datetime.now(UTC).isoformat()

    item: dict[str, dict[str, str]] = {
        "sessionId": {"S": session_id},
        "userId": {"S": user_id},
        "createdAt": {"S": now},
        "lastMessageAt": {"S": now},
    }
    if email:
        item["email"] = {"S": email}

    try:
        dynamodb.put_item(TableName=session_table_name, Item=item)
    except Exception as e:
        logger.error(f"Failed to create session in DynamoDB: {e}")
        raise SessionCreationError(details={"session_id": session_id, "error": str(e)}) from e

    return session_id


@app.post("/session")
def create_session_handler() -> dict[str, Any]:
    """Create a new chat session."""
    try:
        user_id = get_user_id_from_jwt()
        email = get_email_from_jwt()
        session_id = create_session(user_id, email=email)
        return create_api_response(201, {"sessionId": session_id})

    except ChatAPIError as e:
        return create_api_response(e.status_code, e.to_response())
    except Exception as e:
        logger.error(f"Unexpected error in create_session: {e}")
        error_response = create_error_body(e)
        return create_api_response(500, error_response)


@app.get("/sessions")
def list_sessions_handler() -> dict[str, Any]:
    """List all sessions for the authenticated user, sorted by most recent."""
    try:
        user_id = get_user_id_from_jwt()

        response = dynamodb.query(
            TableName=session_table_name,
            IndexName="userIdIndex",
            KeyConditionExpression="userId = :uid",
            ExpressionAttributeValues={":uid": {"S": user_id}},
            ScanIndexForward=False,
            Limit=50,
        )

        sessions = []
        for item in response.get("Items", []):
            session_data = {
                "sessionId": item["sessionId"]["S"],
                "createdAt": item.get("createdAt", {}).get("S"),
                "lastMessageAt": item.get("lastMessageAt", {}).get("S"),
            }
            if "title" in item:
                session_data["title"] = item["title"]["S"]
            sessions.append(session_data)

        return create_api_response(200, {"sessions": sessions})

    except ChatAPIError as e:
        return create_api_response(e.status_code, e.to_response())
    except Exception as e:
        logger.error(f"Unexpected error in list_sessions: {e}")
        error_response = create_error_body(e)
        return create_api_response(500, error_response)


@app.patch("/session/<session_id>")
def update_session_handler(session_id: str) -> dict[str, Any]:
    """Update session metadata (e.g. title)."""
    try:
        user_id = get_user_id_from_jwt()

        session_response = dynamodb.get_item(
            TableName=session_table_name, Key={"sessionId": {"S": session_id}}
        )

        if "Item" not in session_response:
            raise SessionNotFoundError(session_id)

        session_user_id = session_response["Item"].get("userId", {}).get("S")
        if session_user_id != user_id:
            raise ValidationError(reason="Not authorized to update this session")

        body = app.current_event.json_body
        if not body:
            raise ValidationError(reason="Missing request body.")

        title = body.get("title")
        if title is None or not isinstance(title, str):
            raise ValidationError(reason="title must be a non-empty string.")

        title = title.strip()[:100]
        if not title:
            raise ValidationError(reason="title must be a non-empty string.")

        dynamodb.update_item(
            TableName=session_table_name,
            Key={"sessionId": {"S": session_id}},
            UpdateExpression="SET title = :title",
            ExpressionAttributeValues={":title": {"S": title}},
        )

        return create_api_response(200, {"message": "Session updated", "title": title})

    except ChatAPIError as e:
        return create_api_response(e.status_code, e.to_response())
    except Exception as e:
        logger.error(f"Unexpected error in update_session: {e}")
        error_response = create_error_body(e)
        return create_api_response(500, error_response)


@app.delete("/session/<session_id>")
def delete_session_handler(session_id: str) -> dict[str, Any]:
    """Delete a session and all its chat history."""
    try:
        user_id = get_user_id_from_jwt()

        # Verify session exists and belongs to user
        session_response = dynamodb.get_item(
            TableName=session_table_name, Key={"sessionId": {"S": session_id}}
        )

        if "Item" not in session_response:
            raise SessionNotFoundError(session_id)

        session_user_id = session_response["Item"].get("userId", {}).get("S")
        if session_user_id != user_id:
            raise ValidationError(reason="Not authorized to delete this session")

        # Delete all chat history for this session
        history_response = dynamodb.query(
            TableName=message_table_name,
            IndexName="sessionIdKey",
            KeyConditionExpression="sessionId = :sid",
            ExpressionAttributeValues={":sid": {"S": session_id}},
            ProjectionExpression="queryId",
        )

        for item in history_response.get("Items", []):
            query_id = item["queryId"]["S"]
            dynamodb.delete_item(TableName=message_table_name, Key={"queryId": {"S": query_id}})

        # Delete the session itself
        dynamodb.delete_item(TableName=session_table_name, Key={"sessionId": {"S": session_id}})

        return create_api_response(200, {"message": "Session deleted successfully"})

    except ChatAPIError as e:
        return create_api_response(e.status_code, e.to_response())
    except Exception as e:
        logger.error(f"Unexpected error in delete_session: {e}")
        error_response = create_error_body(e)
        return create_api_response(500, error_response)


def update_query_feedback(session_id: str, feedback_request: FeedbackRequest):
    """Update the DynamoDB entry for a particular query's feedback.

    `thumbUp` (BOOL) and `feedback` (S) stay as the canonical scalar fields the
    admin activity GSI filters and summarizes on. When the richer feedback modal
    submits a structured payload, it rides along in a `richFeedback` map (surfaced
    only via the per-query detail endpoint, not the list GSI).
    """
    try:
        # Persist a first-class `rating` scalar ('up' | 'mid' | 'down') so the
        # admin activity list can distinguish the middle rating. `thumbUp`
        # collapses mid→false, so it alone can't. Prefer the structured rating;
        # fall back to deriving it from the boolean for thumb-only submissions.
        rating_value: str | None = None
        rich = feedback_request.rich_feedback
        if rich is not None and rich.rating in ("up", "mid", "down"):
            rating_value = rich.rating
        if rating_value is None:
            rating_value = "up" if feedback_request.thumb_up else "down"

        update_expr = "SET thumbUp = :thumbUp, feedback = :feedback, #rating = :rating"
        expr_values: dict[str, Any] = {
            ":thumbUp": {"BOOL": feedback_request.thumb_up},
            ":feedback": {"S": feedback_request.feedback or ""},
            ":rating": {"S": rating_value},
        }

        if feedback_request.rich_feedback is not None:
            # Serialize via Pydantic (camelCase aliases), then to DynamoDB's
            # attribute-value shape. TypeSerializer produces the {"M": {...}}
            # wrapper for the whole map.
            rich_json = feedback_request.rich_feedback.model_dump(by_alias=True)
            update_expr += ", richFeedback = :richFeedback, feedbackSubmittedAt = :submittedAt"
            expr_values[":richFeedback"] = TypeSerializer().serialize(rich_json)
            expr_values[":submittedAt"] = {"S": datetime.now(UTC).isoformat()}

        # The query must belong to this (already ownership-checked) session;
        # without the condition any queryId could be rated, or created.
        expr_values[":sid"] = {"S": session_id}
        dynamodb.update_item(
            TableName=message_table_name,
            Key={"queryId": {"S": feedback_request.query_id}},
            UpdateExpression=update_expr,
            ConditionExpression="sessionId = :sid",
            ExpressionAttributeValues=expr_values,
            ExpressionAttributeNames={"#rating": "rating"},
        )
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise ValidationError(reason="That query is not part of this session.") from e
        logger.error(f"Failed to update query feedback in DynamoDB: {e}")
        raise DynamoDBError(
            "update_item",
            details={"session_id": session_id, "queryId": feedback_request.query_id},
        ) from e
    except Exception as e:
        logger.error(f"Failed to update query feedback in DynamoDB: {e}")
        raise DynamoDBError(
            "update_item",
            details={
                "session_id": session_id,
                "queryId": feedback_request.query_id,
                "error": str(e),
            },
        ) from e


@app.get("/session/<session_id>/history")
def get_session_history_handler(session_id: str) -> dict[str, Any]:
    """Get chat history for a session."""
    try:
        require_session_owner(session_id)

        response = dynamodb.query(
            TableName=message_table_name,
            IndexName="sessionIdKey",
            KeyConditionExpression="sessionId = :sid",
            ExpressionAttributeValues={":sid": {"S": session_id}},
            ScanIndexForward=True,
        )

        messages = []
        for item in response.get("Items", []):
            message = {
                "queryId": item["queryId"]["S"],
                "query": item.get("query", {}).get("S", ""),
                "answer": item.get("answer", {}).get("S", ""),
                "timestamp": item.get("timestamp", {}).get("S"),
            }

            if "resources" in item:
                deserializer = TypeDeserializer()
                message["resources"] = deserializer.deserialize(item["resources"])

            # Seeded decision flowchart — stored as a JSON string; parse back to
            # the camelCase object the frontend's FlowchartContent expects so the
            # "Walk the flowchart" banner/card survive a reload.
            flowchart_raw = item.get("flowchart", {}).get("S")
            if flowchart_raw:
                try:
                    message["flowchart"] = json.loads(flowchart_raw)
                except (ValueError, TypeError):
                    pass

            messages.append(message)

        return create_api_response(200, {"messages": messages})

    except ChatAPIError as e:
        return create_api_response(e.status_code, e.to_response())
    except Exception as e:
        logger.error(f"Unexpected error in get_session_history: {e}")
        error_response = create_error_body(e)
        return create_api_response(500, error_response)


def _resolve_session_emails(session_ids: set[str]) -> dict[str, str]:
    """Batch-fetch email addresses from the Sessions table for a set of session IDs."""
    if not session_ids:
        return {}
    email_map: dict[str, str] = {}
    batch_keys = [{"sessionId": {"S": sid}} for sid in session_ids]
    for i in range(0, len(batch_keys), 100):
        chunk = batch_keys[i : i + 100]
        try:
            resp = dynamodb.batch_get_item(
                RequestItems={
                    session_table_name: {
                        "Keys": chunk,
                        "ProjectionExpression": "sessionId, email",
                    }
                }
            )
            for item in resp.get("Responses", {}).get(session_table_name, []):
                sid = item.get("sessionId", {}).get("S")
                email = item.get("email", {}).get("S")
                if sid and email:
                    email_map[sid] = email
        except Exception:
            logger.warning("Failed to batch-resolve session emails", exc_info=True)
    return email_map


@app.get("/admin/activity")
def activity_handler() -> dict[str, Any]:
    """Return a lean, paginated activity summary for the admin dashboard."""
    import base64

    try:
        require_admin()
        params = app.current_event.query_string_parameters or {}
        limit = max(1, min(int(params.get("limit", "50")), 200))
        cursor = params.get("cursor")
        after = params.get("after")
        before = params.get("before")
        feedback_filter = params.get("feedback")

        key_condition = "gsi1pk = :pk"
        expr_values: dict[str, Any] = {":pk": {"S": "ALL"}}

        if after and before:
            key_condition += " AND #ts BETWEEN :after AND :before"
            expr_values[":after"] = {"S": after}
            expr_values[":before"] = {"S": before}
        elif after:
            key_condition += " AND #ts >= :after"
            expr_values[":after"] = {"S": after}
        elif before:
            key_condition += " AND #ts < :before"
            expr_values[":before"] = {"S": before}

        # Filters key off the first-class `rating` scalar ('up'|'mid'|'down').
        # `down` matches ONLY true thumbs-down — mixed is its own bucket now.
        # (Legacy rows are backfilled with `rating`, so existence ≡ rated.)
        filter_expression = None
        if feedback_filter in ("up", "mid", "down"):
            filter_expression = "#rating = :rv"
            expr_values[":rv"] = {"S": feedback_filter}
        elif feedback_filter == "rated":
            filter_expression = "attribute_exists(#rating)"
        elif feedback_filter == "unrated":
            filter_expression = "attribute_not_exists(#rating)"

        query_kwargs: dict[str, Any] = {
            "TableName": message_table_name,
            "IndexName": os.environ.get("ACTIVITY_INDEX_NAME", "activityIndexV3"),
            "KeyConditionExpression": key_condition,
            "ExpressionAttributeValues": expr_values,
            "ExpressionAttributeNames": {"#q": "query", "#ts": "timestamp", "#rating": "rating"},
            "ProjectionExpression": "queryId, sessionId, #q, #ts, thumbUp, feedback, #rating",
            "ScanIndexForward": False,
            "ReturnConsumedCapacity": "INDEXES",
        }
        if filter_expression:
            query_kwargs["FilterExpression"] = filter_expression
        if cursor:
            query_kwargs["ExclusiveStartKey"] = json.loads(base64.b64decode(cursor).decode())

        raw_items: list[dict[str, Any]] = []
        last_evaluated_key = None
        evaluated_count = 0
        consumed_capacity = 0.0
        query_count = 0

        while len(raw_items) < limit and query_count < 10 and evaluated_count < 1000:
            query_kwargs["Limit"] = limit - len(raw_items)
            response = dynamodb.query(**query_kwargs)

            query_count += 1
            raw_items.extend(response.get("Items", []))
            evaluated_count += int(response.get("ScannedCount", 0))
            consumed_capacity += float(
                response.get("ConsumedCapacity", {}).get("CapacityUnits", 0.0)
            )
            last_evaluated_key = response.get("LastEvaluatedKey")

            if not filter_expression or not last_evaluated_key:
                break
            query_kwargs["ExclusiveStartKey"] = last_evaluated_key

        deserializer = TypeDeserializer()
        results = []
        session_ids: set[str] = set()
        for item in raw_items:
            deserialized = {k: deserializer.deserialize(v) for k, v in item.items()}
            sid = deserialized.get("sessionId", "")
            if sid:
                session_ids.add(sid)
            results.append(
                {
                    "queryId": deserialized.get("queryId", ""),
                    "sessionId": sid,
                    "query": deserialized.get("query", ""),
                    "timestamp": deserialized.get("timestamp", ""),
                    "thumbUp": deserialized.get("thumbUp"),
                    "rating": deserialized.get("rating"),
                    "feedback": deserialized.get("feedback") or None,
                }
            )

        email_by_session = _resolve_session_emails(session_ids)
        for result in results:
            result["email"] = email_by_session.get(result["sessionId"])

        next_cursor = None
        if last_evaluated_key:
            next_cursor = base64.b64encode(json.dumps(last_evaluated_key).encode()).decode()

        logger.info(
            "Activity list index=%s items=%d evaluated=%d queries=%d capacity=%.2f",
            query_kwargs["IndexName"],
            len(results),
            evaluated_count,
            query_count,
            consumed_capacity,
        )

        return create_api_response(
            200,
            {
                "items": results,
                "count": len(results),
                "nextCursor": next_cursor,
            },
        )

    except ChatAPIError as e:
        return create_api_response(e.status_code, e.to_response())
    except Exception as e:
        logger.error(f"Unexpected error in activity_handler: {e}")
        error_response = create_error_body(e)
        return create_api_response(500, error_response)


@app.get("/admin/activity/<query_id>")
def activity_detail_handler(query_id: str) -> dict[str, Any]:
    """Return a single chat history item by queryId."""
    try:
        require_admin()
        response = dynamodb.get_item(
            TableName=message_table_name,
            Key={"queryId": {"S": query_id}},
        )
        raw_item = response.get("Item")
        if not raw_item:
            return create_api_response(404, {"error": "Query not found"})

        deserializer = TypeDeserializer()
        deserialized = {k: deserializer.deserialize(v) for k, v in raw_item.items()}
        trace_raw = deserialized.get("trace")
        trace = None
        if trace_raw and isinstance(trace_raw, str):
            try:
                trace = json.loads(trace_raw)
            except (json.JSONDecodeError, TypeError):
                trace = None
        elif isinstance(trace_raw, list):
            trace = trace_raw

        sid = deserialized.get("sessionId", "")
        email_by_session = _resolve_session_emails({sid} if sid else set())

        result = {
            "queryId": deserialized.get("queryId", ""),
            "sessionId": sid,
            "query": deserialized.get("query", ""),
            "answer": deserialized.get("answer", ""),
            "timestamp": deserialized.get("timestamp", ""),
            "thumbUp": deserialized.get("thumbUp"),
            "rating": deserialized.get("rating"),
            "feedback": deserialized.get("feedback"),
            "richFeedback": deserialized.get("richFeedback"),
            "feedbackSubmittedAt": deserialized.get("feedbackSubmittedAt"),
            "trace": trace,
            "email": email_by_session.get(sid),
        }
        return create_api_response(200, {"item": result})

    except ChatAPIError as e:
        return create_api_response(e.status_code, e.to_response())
    except Exception as e:
        logger.error(f"Unexpected error in activity_detail_handler: {e}")
        error_response = create_error_body(e)
        return create_api_response(500, error_response)


EXTRACTED_PREFIX = "extracted/"

# Keys the ingestion pipeline writes under extracted/ that are not extracted
# documents. extract.py writes extracted/manifest.json alongside the per-doc
# records; listing it produced a bogus zero-chunk "manifest" document.
EXTRACTED_NON_DOCUMENT_IDS = {"manifest"}

# The chunk index is metadata-only (~150 bytes/chunk), so a page can be large
# without approaching the 6 MB Lambda response cap. Full text is fetched a
# window at a time and is where the real weight is, so its cap is much lower.
CHUNK_INDEX_DEFAULT_LIMIT = 1000
CHUNK_INDEX_MAX_LIMIT = 5000
CHUNK_TEXT_DEFAULT_LIMIT = 1
CHUNK_TEXT_MAX_LIMIT = 25

_s3_client = None


def get_s3_client():
    """Lazily build (and reuse) the S3 client so tests can patch this seam."""
    global _s3_client
    if _s3_client is None:
        _s3_client = boto3.client("s3")
    return _s3_client


def _work_bucket() -> str:
    work_bucket = os.environ.get("WORK_BUCKET_NAME", "")
    if not work_bucket:
        raise ValidationError(reason="WORK_BUCKET_NAME not configured.")
    return work_bucket


def _load_extracted_document(doc_id: str) -> dict[str, Any] | None:
    """Read extracted/{doc_id}.json from the work bucket; None when absent."""
    s3 = get_s3_client()
    try:
        obj = s3.get_object(Bucket=_work_bucket(), Key=f"{EXTRACTED_PREFIX}{doc_id}.json")
    except ClientError as e:
        # boto3 raises NoSuchKey (a ClientError subclass) for a missing object
        # and 404/NoSuchBucket shapes depending on the caller's permissions.
        code = e.response.get("Error", {}).get("Code", "")
        if code in ("NoSuchKey", "NoSuchBucket", "404"):
            return None
        raise
    return json.loads(obj["Body"].read().decode("utf-8"))


def _parse_window(params: dict[str, str], default_limit: int, max_limit: int) -> tuple[int, int]:
    """Parse ?offset=&limit= into a clamped (offset, limit) pair."""
    try:
        offset = max(0, int(params.get("offset", "0")))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = int(params.get("limit", str(default_limit)))
    except (TypeError, ValueError):
        limit = default_limit
    return offset, max(1, min(limit, max_limit))


def _chunk_index_entry(chunk: dict[str, Any], pos: int, doc_id: str) -> dict[str, Any]:
    """Everything the heatmap grid needs — and nothing else. No chunk text."""
    meta = chunk.get("metadata", {}) or {}
    return {
        "chunk_id": chunk.get("chunk_id") or f"{doc_id}_chunk_{pos:04d}",
        "pos": pos,
        "idx": meta.get("chunk_index", pos),
        "char_count": len(chunk.get("text", "") or ""),
        "heading": meta.get("heading") or None,
        "subheading": meta.get("subheading") or None,
        "start_page": meta.get("start_page"),
        "end_page": meta.get("end_page"),
    }


def _chunk_full_entry(chunk: dict[str, Any], pos: int, doc_id: str) -> dict[str, Any]:
    """The index entry plus text and the reference lists shown in the modal."""
    meta = chunk.get("metadata", {}) or {}
    entry = _chunk_index_entry(chunk, pos, doc_id)
    entry.update(
        {
            "text": chunk.get("text", "") or "",
            "s3_key": meta.get("source"),
            "statute_refs": meta.get("statute_refs", []) or [],
            "admin_rule_refs": meta.get("admin_rule_refs", []) or [],
            "edition_year": meta.get("edition_year"),
        }
    )
    return entry


def _document_meta(doc_id: str, data: dict[str, Any], chunks: list[dict[str, Any]]):
    """Document-level stats, always computed over every chunk (not the page)."""
    char_counts = [len(c.get("text", "") or "") for c in chunks]
    return {
        "doc_id": doc_id,
        "title": data.get("title") or None,
        "doc_type": data.get("doc_type") or None,
        "framework_id": data.get("framework_id") or None,
        "authority_level": data.get("authority_level"),
        "source_url": data.get("source_url") or None,
        "chunk_count": len(chunks),
        "total_chars": sum(char_counts),
        "max_chunk_chars": max(char_counts, default=0),
        "min_chunk_chars": min(char_counts, default=0),
    }


@app.get("/admin/chunks/documents")
def chunks_documents_handler() -> Response:
    """List the documents that have been extracted into the work bucket."""
    try:
        require_admin()
        work_bucket = _work_bucket()

        s3 = get_s3_client()
        documents = []
        paginator = s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=work_bucket, Prefix=EXTRACTED_PREFIX):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                if not key.startswith(EXTRACTED_PREFIX) or not key.endswith(".json"):
                    continue
                doc_id = key[len(EXTRACTED_PREFIX) : -len(".json")]
                # A document id is a single path segment; anything nested (a
                # staging cache prefix, say) or on the non-document list is not
                # an extracted document and must not appear as one.
                if not doc_id or "/" in doc_id or doc_id in EXTRACTED_NON_DOCUMENT_IDS:
                    continue
                documents.append(
                    {
                        "doc_id": doc_id,
                        "last_modified": obj["LastModified"].isoformat(),
                        "size_bytes": obj["Size"],
                    }
                )

        documents.sort(key=lambda d: d["doc_id"])
        return create_json_response(200, {"documents": documents, "count": len(documents)})

    except ChatAPIError as e:
        return create_json_response(e.status_code, e.to_response())
    except Exception as e:
        logger.error(f"Unexpected error in chunks_documents_handler: {e}")
        return create_json_response(500, create_error_body(e))


@app.get("/admin/chunks/<docId>/index")
def chunks_index_handler(docId: str) -> Response:
    """Metadata-only projection of a document's chunks, paginated.

    This is what the admin grid loads: no chunk text, so a thousand-chunk WPAM
    volume is a few hundred KB instead of several MB.
    """
    try:
        require_admin()
        params = app.current_event.query_string_parameters or {}
        offset, limit = _parse_window(params, CHUNK_INDEX_DEFAULT_LIMIT, CHUNK_INDEX_MAX_LIMIT)

        data = _load_extracted_document(docId)
        if data is None:
            return create_json_response(404, {"error": f"Document not found: {docId}"})

        chunks = data.get("chunks", []) or []
        window = chunks[offset : offset + limit]
        entries = [_chunk_index_entry(c, offset + i, docId) for i, c in enumerate(window)]
        next_offset = offset + len(window)

        return create_json_response(
            200,
            {
                "document": _document_meta(docId, data, chunks),
                "chunks": entries,
                "offset": offset,
                "limit": limit,
                "total": len(chunks),
                "next_offset": next_offset if next_offset < len(chunks) else None,
            },
        )

    except ChatAPIError as e:
        return create_json_response(e.status_code, e.to_response())
    except Exception as e:
        logger.error(f"Unexpected error in chunks_index_handler: {e}")
        return create_json_response(500, create_error_body(e))


@app.get("/admin/chunks/<docId>/text")
def chunks_text_handler(docId: str) -> Response:
    """Full text for a small window of chunks, fetched on demand.

    ``offset`` is the chunk's position in the document (the ``pos`` field the
    index endpoint returns), not its ``chunk_index`` metadata value.
    """
    try:
        require_admin()
        params = app.current_event.query_string_parameters or {}
        offset, limit = _parse_window(params, CHUNK_TEXT_DEFAULT_LIMIT, CHUNK_TEXT_MAX_LIMIT)

        data = _load_extracted_document(docId)
        if data is None:
            return create_json_response(404, {"error": f"Document not found: {docId}"})

        chunks = data.get("chunks", []) or []
        window = chunks[offset : offset + limit]
        entries = [_chunk_full_entry(c, offset + i, docId) for i, c in enumerate(window)]

        return create_json_response(
            200,
            {
                "doc_id": docId,
                "chunks": entries,
                "offset": offset,
                "limit": limit,
                "total": len(chunks),
            },
        )

    except ChatAPIError as e:
        return create_json_response(e.status_code, e.to_response())
    except Exception as e:
        logger.error(f"Unexpected error in chunks_text_handler: {e}")
        return create_json_response(500, create_error_body(e))


# The metadata this endpoint stamps onto an ad-hoc uploaded document. It must
# match the per-category block in tools/ingestion/config/document_manifest.yaml,
# because extract.py reads framework_id / doc_type / authority_level straight
# off the .metadata.json sidecar. Every framework_id here must be a framework in
# tools/ingestion/config/ingest_config.yaml and every doc_type a key of its
# `doc_types` map (test_ingest_categories.py enforces both) -- an id that is not
# there loads a document into a framework node that does not exist.
INGEST_CATEGORIES = {
    "constitution": {
        "framework_id": "FW-CONSTITUTION",
        "authority_level": 1,
        "doc_type": "constitution",
    },
    "statutes": {"framework_id": "FW-STATUTES", "authority_level": 2, "doc_type": "statute"},
    "admin_rules": {
        "framework_id": "FW-ADMIN-RULES",
        "authority_level": 4,
        "doc_type": "admin_rule",
    },
    "wpam": {"framework_id": "FW-WPAM", "authority_level": 5, "doc_type": "assessment_manual"},
    "faq_pages": {"framework_id": "FW-FAQ", "authority_level": 6, "doc_type": "faq_page"},
    "gov_publications": {"framework_id": "FW-GOV-PUBS", "authority_level": 7, "doc_type": "guide"},
    "news_pages": {"framework_id": "FW-GOV-PUBS", "authority_level": 7, "doc_type": "advisory"},
    "complex_inquiry_pages": {
        "framework_id": "FW-GOV-PUBS",
        "authority_level": 7,
        "doc_type": "advisory",
    },
}


# Hosts /admin/ingest may fetch from: the publishers of the sources in
# tools/ingestion/config/document_manifest.yaml. Https only, and every redirect
# is re-checked, so the endpoint cannot be pointed at an arbitrary or internal
# host. A new publisher needs an entry here.
INGEST_ALLOWED_HOSTS = frozenset(
    {
        "www.revenue.wi.gov",
        "revenue.wi.gov",
        "docs.legis.wisconsin.gov",
        "www.iaao.org",
        "iaao.org",
        "www3.lirealtor.com",
    }
)
# The largest source today is ~23 MB (WPAM Volume 2); the Lambda has 256 MB.
INGEST_MAX_BYTES = 50 * 1024 * 1024


def _is_allowed_ingest_url(url: str) -> bool:
    """True for an https URL on an allowed host, with no credentials or custom port."""
    try:
        parsed = urllib.parse.urlparse(url)
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and (parsed.hostname or "").lower() in INGEST_ALLOWED_HOSTS
        and parsed.username is None
        and port in (None, 443)
    )


class _AllowlistRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only when its target passes the same allowlist."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_allowed_ingest_url(newurl):
            raise urllib.error.URLError(f"redirect to a disallowed URL: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@app.post("/admin/ingest")
def ingest_handler() -> dict[str, Any]:
    """Download documents from URLs, upload to S3, and launch Fargate ingestion.

    Body:
      - urls: list of URL strings (1-10)
      - category: document category key
      - title_override: optional title string
    """

    try:
        require_admin()

        body = app.current_event.json_body
        if not body:
            raise ValidationError(reason="Missing request body.")

        urls = body.get("urls", [])
        category = body.get("category", "")
        title_override = body.get("title_override")

        if not urls or not isinstance(urls, list):
            raise ValidationError(reason="urls must be a non-empty list.")
        if len(urls) > 10:
            raise ValidationError(reason="Maximum 10 URLs per request.")
        if category not in INGEST_CATEGORIES:
            raise ValidationError(reason=f"Invalid category: {category}")

        for url in urls:
            if not isinstance(url, str) or not _is_allowed_ingest_url(url):
                raise ValidationError(reason=f"URL must be https on an allowed source host: {url}")

        s3 = boto3.client("s3")
        raw_bucket = os.environ.get("RAW_BUCKET_NAME", "")
        if not raw_bucket:
            raise ValidationError(reason="Ingestion not configured (RAW_BUCKET_NAME missing).")

        cat_meta = INGEST_CATEGORIES[category]
        results = []
        uploaded_doc_ids: list[str] = []

        for url in urls:
            try:
                doc_id = _make_doc_id(category, url)
                content_bytes, content_type = _download_url(url)

                ext = ".pdf" if "pdf" in content_type else ".txt"
                doc_key = f"raw/{doc_id}/{doc_id}{ext}"
                meta_key = f"raw/{doc_id}/{doc_id}{ext}.metadata.json"

                metadata = {
                    "doc_id": doc_id,
                    "source_url": url,
                    "doc_type": cat_meta["doc_type"],
                    "framework_id": cat_meta["framework_id"],
                    "authority_level": cat_meta["authority_level"],
                    "category": category,
                    # Not in the manifest, so the refresh's prune step must keep it.
                    "origin": "admin-ingest",
                }
                if title_override:
                    metadata["title"] = title_override

                s3.put_object(
                    Bucket=raw_bucket,
                    Key=doc_key,
                    Body=content_bytes,
                    ContentType=content_type,
                )
                s3.put_object(
                    Bucket=raw_bucket,
                    Key=meta_key,
                    Body=json.dumps({"metadataAttributes": metadata}),
                    ContentType="application/json",
                )

                uploaded_doc_ids.append(doc_id)
                results.append(
                    {
                        "status": "success",
                        "url": url,
                        "doc_id": doc_id,
                        "size_bytes": len(content_bytes),
                    }
                )
                logger.info(f"Uploaded to S3: {doc_key} ({len(content_bytes)} bytes)")

            except Exception as e:
                logger.error(f"Failed to download/upload {url}: {e}")
                results.append({"status": "failed", "url": url, "error": str(e)})

        task_arn = None
        if uploaded_doc_ids:
            task_arn = _launch_ingestion_task(uploaded_doc_ids)

        return create_api_response(
            200,
            {
                "results": results,
                "task_arn": task_arn,
            },
        )

    except ChatAPIError as e:
        return create_api_response(e.status_code, e.to_response())
    except Exception as e:
        logger.error(f"Unexpected error in ingest_handler: {e}")
        error_response = create_error_body(e)
        return create_api_response(500, error_response)


def _download_url(url: str) -> tuple[bytes, str]:
    """Download an allowlisted URL and return (content_bytes, content_type)."""
    if not _is_allowed_ingest_url(url):
        raise ValueError(f"URL is not on the ingest allowlist: {url}")
    opener = urllib.request.build_opener(_AllowlistRedirectHandler)
    req = urllib.request.Request(url, headers={"User-Agent": "WI-DOR-Bot/1.0"})
    with opener.open(req, timeout=30) as resp:
        content_type = resp.headers.get("Content-Type", "application/octet-stream")
        content_bytes = resp.read(INGEST_MAX_BYTES + 1)
    if len(content_bytes) > INGEST_MAX_BYTES:
        raise ValueError(f"Download exceeds {INGEST_MAX_BYTES // (1024 * 1024)} MB: {url}")
    return content_bytes, content_type


def _launch_ingestion_task(doc_ids: list[str]) -> str | None:
    """Launch a Fargate task to process uploaded documents through extract→embed→load."""
    cluster_arn = os.environ.get("INGESTION_CLUSTER_ARN", "")
    task_def_arn = os.environ.get("INGESTION_TASK_DEF_ARN", "")
    subnet_ids = os.environ.get("INGESTION_SUBNET_IDS", "")
    security_group_id = os.environ.get("INGESTION_SECURITY_GROUP_ID", "")

    if not all([cluster_arn, task_def_arn, subnet_ids, security_group_id]):
        logger.warning("Ingestion ECS config missing — skipping Fargate launch")
        return None

    source_filter = _common_prefix(doc_ids)
    if not source_filter:
        source_filter = doc_ids[0]

    ecs = boto3.client("ecs")
    subnets = [s.strip() for s in subnet_ids.split(",") if s.strip()]

    env_overrides = [
        {"name": "PHASE", "value": "full"},
        {"name": "SOURCE_FILTER", "value": source_filter},
        {"name": "FORCE", "value": "true"},
    ]

    try:
        response = ecs.run_task(
            cluster=cluster_arn,
            taskDefinition=task_def_arn,
            launchType="FARGATE",
            networkConfiguration={
                "awsvpcConfiguration": {
                    "subnets": subnets,
                    "securityGroups": [security_group_id],
                    "assignPublicIp": "ENABLED",
                }
            },
            overrides={
                "containerOverrides": [
                    {
                        "name": "ingestion",
                        "environment": env_overrides,
                    }
                ]
            },
        )
        task_arn = response["tasks"][0]["taskArn"] if response.get("tasks") else None
        logger.info(f"Launched ingestion task: {task_arn} (filter={source_filter})")
        return task_arn
    except Exception as e:
        logger.error(f"Failed to launch Fargate task: {e}")
        return None


def _common_prefix(strings: list[str]) -> str:
    """Find the longest common prefix of a list of strings."""
    if not strings:
        return ""
    prefix = strings[0]
    for s in strings[1:]:
        while not s.startswith(prefix):
            prefix = prefix[:-1]
            if not prefix:
                return ""
    return prefix


def _make_doc_id(category: str, url: str) -> str:
    """Derive a stable document ID from category + URL (mirrors scrape_documents.py logic)."""
    import re

    parsed = urllib.parse.urlparse(url)
    path = urllib.parse.unquote(parsed.path)
    stem = path.rstrip("/").rsplit("/", 1)[-1]
    stem = re.sub(r"\.[^.]+$", "", stem)
    stem = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")

    if stem in ("home", "index", "main", "default"):
        parent = path.rstrip("/").rsplit("/", 2)
        if len(parent) >= 2:
            parent_name = re.sub(r"[^a-z0-9]+", "-", parent[-2].lower()).strip("-")
            stem = f"{parent_name}-{stem}" if parent_name else stem

    return f"{category}-{stem}"


@app.post("/session/<session_id>/feedback")
def feedback_handler(session_id) -> dict[str, Any]:
    """Assign feedback to a particular query."""
    try:
        require_session_owner(session_id)

        body = app.current_event.json_body
        feedback_request = validate_feedback_request(body)

        update_query_feedback(session_id, feedback_request)

        response_body = {
            "message": "Feedback assigned successfully",
            "queryId": feedback_request.query_id,
        }

        return create_api_response(200, response_body)

    except ChatAPIError as e:
        return create_api_response(e.status_code, e.to_response())
    except Exception as e:
        logger.error(f"Unexpected error in feedback_handler: {e}")
        error_response = create_error_body(e)
        return create_api_response(500, error_response)


def update_session_timestamp(session_id: str) -> None:
    """Update the lastMessageAt timestamp for a session."""
    now = datetime.now(UTC).isoformat()
    try:
        dynamodb.update_item(
            TableName=session_table_name,
            Key={"sessionId": {"S": session_id}},
            UpdateExpression="SET lastMessageAt = :timestamp",
            ExpressionAttributeValues={":timestamp": {"S": now}},
        )
    except Exception as e:
        logger.error(f"Failed to update session timestamp: {e}")
        # Non-critical error, don't raise


def set_session_title_if_missing(session_id: str, message: str) -> None:
    """Set session title from the first message, only if no title exists yet."""
    title = message.strip()[:50]
    try:
        dynamodb.update_item(
            TableName=session_table_name,
            Key={"sessionId": {"S": session_id}},
            UpdateExpression="SET title = :title",
            ConditionExpression="attribute_not_exists(title)",
            ExpressionAttributeValues={":title": {"S": title}},
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            pass
        else:
            logger.error(f"Failed to set session title: {e}")
    except Exception as e:
        logger.error(f"Failed to set session title: {e}")


@app.post("/session/<session_id>/message")
def send_message_handler(session_id: str) -> dict[str, Any]:
    """Process chat message and emit EventBridge event with session information"""
    query_id = str(uuid.uuid4())

    try:
        require_session_owner(session_id)
        check_message_rate_limit(get_user_id_from_jwt())

        body = app.current_event.json_body
        message_request = validate_message_request(body)

        logger.info(f"Processing message with query_id {query_id} for session {session_id}")

        write_pending_message(session_id, query_id, message_request.message)
        emit_message_event(
            session_id,
            message_request.message,
            query_id,
            message_request.persona,
        )
        update_session_timestamp(session_id)
        set_session_title_if_missing(session_id, message_request.message)

        response_body = {
            "message": "Message received and processing started",
            "queryId": query_id,
        }

        return create_api_response(200, response_body)

    except ChatAPIError as e:
        response = create_error_response(e, {"query_id": query_id})
        logger.error(f"Error returned in send_message_handler: {response}", exc_info=True)
        return response
    except Exception as e:
        logger.error(f"Unexpected error in send_message: {e}", exc_info=True)
        error_response = create_error_body(e, {"query_id": query_id})
        return create_api_response(500, error_response)


def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    """Main Lambda handler function."""
    try:
        logger.info(f"Received event: {event}")
        response = app.resolve(event, context)
        return response
    except Exception as e:
        logger.error(f"Unhandled error in main handler: {e}", exc_info=True)
        error_response = create_error_body(e)
        return create_api_response(500, error_response)
