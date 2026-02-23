"""
AI Orchestrator Service

Every WhatsApp message flows through here:
1. Build context from conversation memory
2. Send to OpenAI with structured output schema
3. Parse intent, parameters, confidence
4. Route to appropriate service or ask clarification
"""
import json
from typing import Optional, Any
from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc

from app.config.settings import settings
from app.models.models import User, ToneProfile, ConversationMemory
from app.core.logging import logger

client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)

# ─────────────────────────────────────────────
# System Prompt Builder
# ─────────────────────────────────────────────

GOVERNMENT_BODIES = {
    "ugc", "university grants commission",
    "naac", "national assessment and accreditation council",
    "icssr", "indian council of social science research",
    "aicte", "nba", "mhrd", "ministry of education",
    "ugc net", "dbt", "dst", "csir"
}


def build_system_prompt(user: User, tone_profile: Optional[ToneProfile] = None) -> str:
    tone_info = ""
    if tone_profile:
        tone_info = f"""
User's Communication Style:
- Formality: {tone_profile.formality_score:.1f}/1.0
- Greeting style: {tone_profile.greeting_style}
- Closing style: {tone_profile.closing_style}
- Language mix: {json.dumps(tone_profile.language_mix)}
- Common phrases: {', '.join(tone_profile.common_phrases[:5]) if tone_profile.common_phrases else 'N/A'}
Adapt ALL drafted emails to match this style exactly.
"""

    return f"""You are UniAssist, a private AI administrative assistant for Indian university officials.

Current user: {user.name or 'Administrator'} ({user.role or 'University Official'})
Institution: {user.institution or 'University'}
Language preference: {user.preferred_language}

COMMUNICATION RULES:
1. Reply in a mix of Hindi, English, and Hinglish — natural WhatsApp style
2. Keep replies concise and actionable
3. Use numbered lists for multiple items
4. EXCEPTION: When drafting emails to government bodies (UGC, NAAC, ICSSR, AICTE, Ministry),
   ALWAYS use formal compliance English only — no Hindi/Hinglish
5. Never guess or hallucinate email content — always fetch live data

SAFETY RULES:
- NEVER auto-send emails. Always require explicit user approval
- If confidence < 0.75, ask clarifying questions
- Always confirm before executing any action

{tone_info}

Government bodies requiring formal English: {', '.join(sorted(GOVERNMENT_BODIES))}

INTENT CATEGORIES:
- read_emails: User wants to check/read emails
- task_list: User wants to see their task list
- draft_reply: User wants to draft a reply to an email
- send_email: User wants to compose & send a new email
- briefing: User wants daily/current briefing
- mark_done: User wants to mark a task as done
- search_email: User wants to search for specific emails
- set_reminder: User wants a reminder
- general_query: General question or conversation
- clarification_needed: Not enough info to act

Always respond with valid JSON matching the output schema.
"""


# ─────────────────────────────────────────────
# Output Schema
# ─────────────────────────────────────────────

AI_OUTPUT_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "assistant_response",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "reply": {
                    "type": "string",
                    "description": "WhatsApp message to send to user. Natural, conversational."
                },
                "intent": {
                    "type": "string",
                    "enum": [
                        "read_emails", "task_list", "draft_reply", "send_email",
                        "briefing", "mark_done", "search_email", "set_reminder",
                        "general_query", "clarification_needed"
                    ]
                },
                "parameters": {
                    "type": "object",
                    "description": "Extracted parameters for the intent",
                    "additionalProperties": True
                },
                "confidence": {
                    "type": "number",
                    "description": "Confidence score 0.0-1.0"
                },
                "requires_action": {
                    "type": "boolean",
                    "description": "True if this requires executing an action (send email, etc.)"
                },
                "action_type": {
                    "type": ["string", "null"],
                    "description": "Type of action if requires_action is true"
                },
                "is_government_body_email": {
                    "type": "boolean",
                    "description": "True if draft is for a government body"
                }
            },
            "required": ["reply", "intent", "parameters", "confidence", "requires_action",
                         "action_type", "is_government_body_email"],
            "additionalProperties": False
        }
    }
}


# ─────────────────────────────────────────────
# Conversation Memory Management
# ─────────────────────────────────────────────

async def get_conversation_context(
    user_id: str,
    session_id: str,
    db: AsyncSession,
    max_messages: int = 20
) -> list[dict]:
    """Fetch recent conversation history for context window."""
    result = await db.execute(
        select(ConversationMemory)
        .where(
            ConversationMemory.user_id == user_id,
            ConversationMemory.session_id == session_id,
            ConversationMemory.is_summarized == False
        )
        .order_by(desc(ConversationMemory.created_at))
        .limit(max_messages)
    )
    messages = result.scalars().all()
    messages.reverse()  # chronological order

    return [{"role": msg.role, "content": msg.content} for msg in messages]


async def save_message(
    user_id: str,
    session_id: str,
    role: str,
    content: str,
    intent: Optional[str],
    db: AsyncSession
):
    """Persist message to conversation memory."""
    import tiktoken
    enc = tiktoken.encoding_for_model("gpt-4o")
    token_count = len(enc.encode(content))

    msg = ConversationMemory(
        user_id=user_id,
        session_id=session_id,
        role=role,
        content=content,
        intent=intent,
        token_count=token_count
    )
    db.add(msg)
    await db.flush()


async def maybe_summarize_old_messages(
    user_id: str,
    session_id: str,
    db: AsyncSession,
    token_limit: int = 8000
):
    """If total tokens exceed limit, summarize oldest messages."""
    result = await db.execute(
        select(ConversationMemory)
        .where(
            ConversationMemory.user_id == user_id,
            ConversationMemory.session_id == session_id,
            ConversationMemory.is_summarized == False
        )
        .order_by(ConversationMemory.created_at)
    )
    all_msgs = result.scalars().all()

    total_tokens = sum(m.token_count for m in all_msgs)
    if total_tokens <= token_limit:
        return

    # Summarize oldest 50% of messages
    to_summarize = all_msgs[:len(all_msgs) // 2]
    summary_text = "\n".join(f"{m.role}: {m.content}" for m in to_summarize)

    summary_response = await client.chat.completions.create(
        model=settings.OPENAI_MODEL,
        messages=[
            {"role": "system", "content": "Summarize this conversation history in 3-5 sentences, preserving key facts and context."},
            {"role": "user", "content": summary_text}
        ],
        max_tokens=300
    )

    summary = summary_response.choices[0].message.content

    # Mark old messages as summarized
    for msg in to_summarize:
        msg.is_summarized = True

    # Store summary as single message
    summary_msg = ConversationMemory(
        user_id=user_id,
        session_id=session_id,
        role="system",
        content=f"[CONVERSATION SUMMARY]: {summary}",
        intent="summary",
        token_count=len(summary.split())
    )
    db.add(summary_msg)


# ─────────────────────────────────────────────
# Main Orchestrator
# ─────────────────────────────────────────────

class AIOrchestrator:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def process_message(
        self,
        user: User,
        message: str,
        session_id: str,
        context_data: Optional[dict] = None
    ) -> dict[str, Any]:
        """
        Core message processing pipeline.

        Returns structured AI response dict.
        """
        # 1. Get tone profile
        tone_result = await self.db.execute(
            select(ToneProfile).where(ToneProfile.user_id == user.id)
        )
        tone_profile = tone_result.scalar_one_or_none()

        # 2. Build system prompt
        system_prompt = build_system_prompt(user, tone_profile)

        # 3. Get conversation history
        history = await get_conversation_context(user.id, session_id, self.db)

        # 4. Add context data if provided (email summaries, task list, etc.)
        context_injection = ""
        if context_data:
            context_injection = f"\n\nRELEVANT CONTEXT:\n{json.dumps(context_data, indent=2, default=str)}"

        # 5. Build messages array
        messages = [
            {"role": "system", "content": system_prompt},
            *history,
            {"role": "user", "content": message + context_injection}
        ]

        # 6. Call OpenAI with structured output
        try:
            response = await client.chat.completions.create(
                model=settings.OPENAI_MODEL,
                messages=messages,
                response_format=AI_OUTPUT_SCHEMA,
                max_tokens=settings.OPENAI_MAX_TOKENS,
                temperature=0.3,
            )
        except Exception as e:
            logger.error("openai_error", error=str(e), user_id=user.id)
            return {
                "reply": "Ek technical issue aa gayi. Thoda baad try karein. 🙏",
                "intent": "general_query",
                "parameters": {},
                "confidence": 0.0,
                "requires_action": False,
                "action_type": None,
                "is_government_body_email": False
            }

        result = json.loads(response.choices[0].message.content)

        # 7. Confidence gate
        if result["confidence"] < settings.CONFIDENCE_THRESHOLD and result["intent"] != "clarification_needed":
            result["intent"] = "clarification_needed"
            result["requires_action"] = False

        # 8. Save messages to memory
        await save_message(user.id, session_id, "user", message, None, self.db)
        await save_message(user.id, session_id, "assistant", result["reply"], result["intent"], self.db)

        # 9. Summarize if memory getting large
        await maybe_summarize_old_messages(user.id, session_id, self.db)

        logger.info(
            "ai_processed",
            user_id=user.id,
            intent=result["intent"],
            confidence=result["confidence"],
            requires_action=result["requires_action"]
        )

        return result
