"""HTTP intake and receipt lookup for signed Miniflux webhook deliveries."""

import hashlib
import json
import logging

from flask import Blueprint, Response, g, request

from services import webhook_queue, webhook_tasks

logger = logging.getLogger(__name__)
webhook_bp = Blueprint("webhook", __name__)


@webhook_bp.route("/webhook", methods=["POST"])
def webhook_receiver():
    """验签后严格同步任务及原始消息回执；202只表示接收保全。"""
    body = request.get_data()
    if not _delivery_header_valid(body):
        return _delivery_response({"error": "delivery_identity_mismatch"}, 400)
    try:
        task = getattr(g, "_admission_frozen_delivery_task", None)
        if task is None:
            task = webhook_tasks.normalize_webhook_delivery(body)
    except webhook_tasks.WebhookPayloadError as error:
        return _delivery_response(error.payload, error.status)
    submission, receipt = webhook_queue.submit_webhook_delivery(task, body)
    if not submission or submission in {"full", "conflict"}:
        error = "delivery_identity_conflict" if submission == "conflict" else "durable_handoff_unconfirmed"
        response = Response(
            json.dumps({"error": error, "retry_after": 30}),
            status=503,
            mimetype="application/json",
        )
        response.headers["Retry-After"] = "30"
        return response

    return _delivery_response({
        **receipt, "status": "duplicate" if submission == "duplicate" else "received",
        "processed": receipt["state"] == "completed",
    }, 202)


def _delivery_header_valid(body: bytes) -> bool:
    supplied = request.headers.get("X-AI-Filter-Delivery-ID")
    return supplied is None or supplied == hashlib.sha256(body).hexdigest()


def _delivery_response(payload: dict, status: int) -> Response:
    response = Response(json.dumps(payload), status=status, mimetype="application/json")
    response.headers["Cache-Control"] = "no-store"
    return response


@webhook_bp.route("/webhook/receipt", methods=["POST"])
def webhook_receipt():
    """Use the original signed body, never a credential-bearing query string."""
    body = request.get_data()
    if not _delivery_header_valid(body):
        return _delivery_response({"error": "delivery_identity_mismatch"}, 400)
    try:
        receipt = webhook_queue.lookup_delivery_receipt(body)
        if receipt is None:
            return _delivery_response({"error": "receipt_unknown", "durable": False}, 404)
        return _delivery_response({**receipt, "status": "receipt"}, 200)
    except Exception:
        logger.exception("[Webhook] durable receipt cannot be confirmed")
        return _delivery_response({"error": "receipt_unconfirmed", "durable": False}, 503)
