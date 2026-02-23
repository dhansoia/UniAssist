"""
WhatsApp Webhook Endpoint

Handles:
1. GET - webhook verification from Meta
2. POST - incoming messages, including text and button replies
"""
import json
from fastapi import APIRouter, Request, Response, HTTPException, Depends
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.database import get_db
from app.core.security import validate_whatsapp_signature
from app.config.settings import settings
from app.models.models import User, Integration, IntegrationProvider, PendingAction, ActionStatus
from app.integrations.whatsapp.service import (
    parse_whatsapp_webhook, send_whatsapp_message, is_approval_response
)
from app.ai.orchestrator import AIOrchestrator
from app.services.approval_engine import (
    create_pending_action, process_approval, process_text_approval
)
from app.services.email_processor import process_and_store_emails
from app.ai.tone_learning import extract_tone_from_emails, generate_tone_aware_draft
from app.models.models import ActionType
from app.core.logging import logger

router = APIRouter(prefix="/webhook", tags=["webhook"])


@router.get("/whatsapp")
async def verify_webhook(request: Request):
    """Meta webhook verification."""
    params = dict(request.query_params)
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")

    if mode == "subscribe" and token == settings.WHATSAPP_WEBHOOK_VERIFY_TOKEN:
        logger.info("whatsapp_webhook_verified")
        return Response(content=challenge, media_type="text/plain")

    raise HTTPException(status_code=403, detail="Verification failed")


@router.post("/whatsapp")
async def receive_message(
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """Process incoming WhatsApp messages."""
    raw_body = await request.body()

    # 1. Validate webhook signature
    signature = request.headers.get("X-Hub-Signature-256", "")
    if not validate_whatsapp_signature(raw_body, signature):
        logger.warning("whatsapp_invalid_signature")
        raise HTTPException(status_code=403, detail="Invalid signature")

    payload = json.loads(raw_body)

    # 2. Parse message
    msg = parse_whatsapp_webhook(payload)
    if not msg:
        return {"status": "ok"}  # Status update or non-message event

    from_number = msg["from_number"]
    text = msg["text"]
    interactive_reply_id = msg.get("interactive_reply_id")

    logger.info("whatsapp_message_received", from_number=from_number[:8] + "****",
                intent_type=msg["type"])

    # 3. Find or create user
    user_result = await db.execute(
        select(User).where(User.whatsapp_number == from_number)
    )
    user = user_result.scalar_one_or_none()

    if not user:
        # Auto-create user on first message
        user = User(
            whatsapp_number=from_number,
            name=msg.get("contact_name", ""),
        )
        db.add(user)
        await db.flush()

        await send_whatsapp_message(
            to=from_number,
            text=(
                f"Namaste! 🙏 Main UniAssist hoon — aapka AI administrative assistant.\n\n"
                f"Shuru karne ke liye apna Gmail ya Outlook connect karein:\n"
                f"👉 {settings.API_V1_PREFIX}/integrations/gmail/connect\n\n"
                f"Kya madad chahiye?"
            )
        )
        return {"status": "ok"}

    # 4. Handle button reply (approval/rejection)
    if interactive_reply_id:
        reply = await process_approval(user, interactive_reply_id, text, db)
        if reply:
            await send_whatsapp_message(to=from_number, text=reply)
            return {"status": "ok"}

    # 5. Check if text is approval response for pending action
    pending_check = await process_text_approval(user, text, db)
    if pending_check:
        await send_whatsapp_message(to=from_number, text=pending_check)
        return {"status": "ok"}

    # 6. AI Orchestration
    session_id = f"{user.id}_{from_number[-4:]}"  # Simple session per user

    # Fetch context data for AI (recent emails, tasks)
    context_data = await _build_context(user, db)

    orchestrator = AIOrchestrator(db)
    ai_result = await orchestrator.process_message(
        user=user,
        message=text,
        session_id=session_id,
        context_data=context_data
    )

    # 7. Handle action intents
    if ai_result.get("requires_action") and ai_result.get("action_type"):
        await _handle_action_intent(user, ai_result, db)
    else:
        # Just send the AI reply
        await send_whatsapp_message(
            to=from_number,
            text=ai_result["reply"],
            reply_to_message_id=msg["message_id"]
        )

    return {"status": "ok"}


async def _build_context(user, db: AsyncSession) -> dict:
    """Build context data to inject into AI prompt."""
    from app.models.models import EmailMetadata, Task, TaskPriority, TaskStatus
    from sqlalchemy import and_
    from datetime import datetime, timedelta

    context = {}

    # Recent urgent emails
    email_result = await db.execute(
        select(EmailMetadata).where(
            and_(
                EmailMetadata.user_id == user.id,
                EmailMetadata.ai_priority.in_([TaskPriority.URGENT, TaskPriority.HIGH]),
                EmailMetadata.is_archived == False
            )
        ).order_by(EmailMetadata.received_at.desc()).limit(5)
    )
    emails = email_result.scalars().all()

    context["urgent_emails"] = [
        {
            "id": str(e.id),
            "from": f"{e.sender_name} <{e.sender_email}>",
            "subject": e.subject,
            "summary": e.ai_summary,
            "priority": str(e.ai_priority.value) if e.ai_priority else "medium",
            "received": str(e.received_at),
            "is_government_body": e.is_government_body,
            "org_type": e.sender_org_type,
        }
        for e in emails
    ]

    # Pending tasks
    task_result = await db.execute(
        select(Task).where(
            and_(
                Task.user_id == user.id,
                Task.status == TaskStatus.PENDING
            )
        ).order_by(Task.created_at.desc()).limit(5)
    )
    tasks = task_result.scalars().all()

    context["pending_tasks"] = [
        {
            "id": str(t.id),
            "title": t.title,
            "priority": str(t.priority.value) if t.priority else "medium",
            "due": str(t.due_date) if t.due_date else None,
        }
        for t in tasks
    ]

    return context


async def _handle_action_intent(user: User, ai_result: dict, db: AsyncSession):
    """Create pending action and send draft for approval."""
    params = ai_result.get("parameters", {})
    action_type_str = ai_result.get("action_type", "send_email")

    action_type_map = {
        "send_email": ActionType.SEND_EMAIL,
        "reply_email": ActionType.REPLY_EMAIL,
        "create_draft": ActionType.CREATE_DRAFT,
        "forward_email": ActionType.FORWARD_EMAIL,
    }
    action_type = action_type_map.get(action_type_str, ActionType.SEND_EMAIL)

    # Determine provider
    integration_result = await db.execute(
        select(Integration).where(
            Integration.user_id == user.id,
            Integration.is_active == True
        ).limit(1)
    )
    integration = integration_result.scalar_one_or_none()
    provider = integration.provider if integration else IntegrationProvider.GMAIL

    # Add provider to params
    params["provider"] = str(provider.value)

    # Generate tone-aware draft if body not already provided
    if not params.get("body") and params.get("to") and params.get("subject"):
        from app.models.models import ToneProfile
        tone_result = await db.execute(
            select(ToneProfile).where(ToneProfile.user_id == user.id)
        )
        tone_profile = tone_result.scalar_one_or_none()

        draft_body = await generate_tone_aware_draft(
            user=user,
            tone_profile=tone_profile,
            draft_context=params,
            is_government_body=ai_result.get("is_government_body_email", False)
        )
        params["body"] = draft_body

    source_email_id = params.pop("source_email_id", None)

    await create_pending_action(
        user=user,
        action_type=action_type,
        parameters=params,
        draft_preview=params.get("body", ai_result["reply"])[:1000],
        source_email_id=source_email_id,
        db=db
    )
