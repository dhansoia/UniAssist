"""
SQLAlchemy Models — Privacy-first hybrid design.
Raw email bodies are NEVER stored. Only metadata + AI summaries.
"""
import uuid
from datetime import datetime
from sqlalchemy import (
    Column, String, Boolean, Float, Integer, DateTime,
    Text, JSON, ForeignKey, Enum as SAEnum, Index
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship, declarative_base
from pgvector.sqlalchemy import Vector
import enum

Base = declarative_base()


def gen_uuid():
    return str(uuid.uuid4())


# ─────────────────────────────────────────────
# Enums
# ─────────────────────────────────────────────

class IntegrationProvider(str, enum.Enum):
    GMAIL = "gmail"
    OUTLOOK = "outlook"


class TaskPriority(str, enum.Enum):
    URGENT = "urgent"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class TaskStatus(str, enum.Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    DISMISSED = "dismissed"


class ActionStatus(str, enum.Enum):
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXECUTED = "executed"
    FAILED = "failed"


class ActionType(str, enum.Enum):
    SEND_EMAIL = "send_email"
    REPLY_EMAIL = "reply_email"
    CREATE_DRAFT = "create_draft"
    FORWARD_EMAIL = "forward_email"


# ─────────────────────────────────────────────
# Users
# ─────────────────────────────────────────────

class User(Base):
    __tablename__ = "users"

    id = Column(UUID(as_uuid=False), primary_key=True, default=gen_uuid)
    whatsapp_number = Column(String(20), unique=True, nullable=False, index=True)
    name = Column(String(200))
    role = Column(String(100))  # Registrar, Dean, HOD, etc.
    institution = Column(String(300))
    email = Column(String(300))
    is_active = Column(Boolean, default=True)
    timezone = Column(String(50), default="Asia/Kolkata")
    preferred_language = Column(String(10), default="hi")  # en/hi/hinglish
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    last_seen_at = Column(DateTime)

    # Relationships
    integrations = relationship("Integration", back_populates="user", cascade="all, delete-orphan")
    email_metadata = relationship("EmailMetadata", back_populates="user", cascade="all, delete-orphan")
    tasks = relationship("Task", back_populates="user", cascade="all, delete-orphan")
    tone_profile = relationship("ToneProfile", back_populates="user", uselist=False, cascade="all, delete-orphan")
    conversations = relationship("ConversationMemory", back_populates="user", cascade="all, delete-orphan")
    pending_actions = relationship("PendingAction", back_populates="user", cascade="all, delete-orphan")
    audit_logs = relationship("AuditLog", back_populates="user", cascade="all, delete-orphan")


# ─────────────────────────────────────────────
# Integrations (OAuth tokens — AES encrypted)
# ─────────────────────────────────────────────

class Integration(Base):
    __tablename__ = "integrations"

    id = Column(UUID(as_uuid=False), primary_key=True, default=gen_uuid)
    user_id = Column(UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    provider = Column(SAEnum(IntegrationProvider), nullable=False)
    email_address = Column(String(300))
    # All token fields are AES-256 encrypted at application layer
    encrypted_access_token = Column(Text)
    encrypted_refresh_token = Column(Text)
    token_expiry = Column(DateTime)
    scopes = Column(JSONB, default=list)
    is_active = Column(Boolean, default=True)
    last_synced_at = Column(DateTime)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = relationship("User", back_populates="integrations")

    __table_args__ = (
        Index("ix_integrations_user_provider", "user_id", "provider"),
    )


# ─────────────────────────────────────────────
# Email Metadata (NO body stored)
# ─────────────────────────────────────────────

class EmailMetadata(Base):
    __tablename__ = "email_metadata"

    id = Column(UUID(as_uuid=False), primary_key=True, default=gen_uuid)
    user_id = Column(UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    integration_id = Column(UUID(as_uuid=False), ForeignKey("integrations.id", ondelete="CASCADE"))
    provider = Column(SAEnum(IntegrationProvider), nullable=False)

    # Remote reference — used to fetch live body when needed
    remote_message_id = Column(String(500), nullable=False)
    thread_id = Column(String(500))

    # Metadata only
    sender_email = Column(String(300))
    sender_name = Column(String(300))
    recipient_emails = Column(JSONB, default=list)
    subject = Column(String(998))
    received_at = Column(DateTime, index=True)
    has_attachments = Column(Boolean, default=False)
    labels = Column(JSONB, default=list)

    # AI-generated — no raw content
    ai_summary = Column(Text)           # ≤200 word summary
    ai_priority = Column(SAEnum(TaskPriority))
    ai_action_required = Column(Boolean, default=False)
    ai_deadline = Column(DateTime)
    ai_category = Column(String(100))   # compliance/finance/academic/hr/admin
    is_government_body = Column(Boolean, default=False)
    sender_org_type = Column(String(100))  # ugc/naac/icssr/ministry/internal

    is_read = Column(Boolean, default=False)
    is_archived = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("User", back_populates="email_metadata")

    __table_args__ = (
        Index("ix_email_metadata_user_received", "user_id", "received_at"),
        Index("ix_email_metadata_priority", "user_id", "ai_priority"),
    )


# ─────────────────────────────────────────────
# Tasks
# ─────────────────────────────────────────────

class Task(Base):
    __tablename__ = "tasks"

    id = Column(UUID(as_uuid=False), primary_key=True, default=gen_uuid)
    user_id = Column(UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    source_email_id = Column(UUID(as_uuid=False), ForeignKey("email_metadata.id", ondelete="SET NULL"), nullable=True)

    title = Column(String(500), nullable=False)
    description = Column(Text)
    priority = Column(SAEnum(TaskPriority), default=TaskPriority.MEDIUM)
    status = Column(SAEnum(TaskStatus), default=TaskStatus.PENDING)
    due_date = Column(DateTime)
    is_compliance = Column(Boolean, default=False)
    tags = Column(JSONB, default=list)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    completed_at = Column(DateTime)

    user = relationship("User", back_populates="tasks")

    __table_args__ = (
        Index("ix_tasks_user_priority_status", "user_id", "priority", "status"),
    )


# ─────────────────────────────────────────────
# Tone Profile (pgvector embedding)
# ─────────────────────────────────────────────

class ToneProfile(Base):
    __tablename__ = "tone_profiles"

    id = Column(UUID(as_uuid=False), primary_key=True, default=gen_uuid)
    user_id = Column(UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True)

    formality_score = Column(Float)      # 0.0 (casual) → 1.0 (very formal)
    politeness_index = Column(Float)
    avg_sentence_length = Column(Float)
    greeting_style = Column(String(200)) # "Dear Prof.", "Respected Sir", "Hi"
    closing_style = Column(String(200))  # "Regards", "With warm regards", "Thanks"
    common_phrases = Column(JSONB, default=list)
    language_mix = Column(JSONB)         # {"english": 0.8, "hindi": 0.2}

    # pgvector embedding of tone characteristics
    tone_embedding = Column(Vector(1536))

    samples_analyzed = Column(Integer, default=0)
    last_updated_at = Column(DateTime, default=datetime.utcnow)
    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("User", back_populates="tone_profile")


# ─────────────────────────────────────────────
# Conversation Memory (rolling window)
# ─────────────────────────────────────────────

class ConversationMemory(Base):
    __tablename__ = "conversation_memory"

    id = Column(UUID(as_uuid=False), primary_key=True, default=gen_uuid)
    user_id = Column(UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    session_id = Column(String(100), index=True)

    role = Column(String(20), nullable=False)   # user / assistant
    content = Column(Text, nullable=False)
    intent = Column(String(100))
    token_count = Column(Integer, default=0)

    # When window exceeds limit, older messages are summarized & discarded
    is_summarized = Column(Boolean, default=False)
    summary_ref_id = Column(UUID(as_uuid=False), nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("User", back_populates="conversations")

    __table_args__ = (
        Index("ix_conv_user_session", "user_id", "session_id", "created_at"),
    )


# ─────────────────────────────────────────────
# Pending Actions (approval gate)
# ─────────────────────────────────────────────

class PendingAction(Base):
    __tablename__ = "pending_actions"

    id = Column(UUID(as_uuid=False), primary_key=True, default=gen_uuid)
    user_id = Column(UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    action_type = Column(SAEnum(ActionType), nullable=False)
    status = Column(SAEnum(ActionStatus), default=ActionStatus.PENDING_APPROVAL)

    # Action parameters — fully validated before storage
    parameters = Column(JSONB, nullable=False)   # to, subject, body, etc.
    draft_preview = Column(Text)                 # WhatsApp-formatted preview
    source_email_id = Column(UUID(as_uuid=False), ForeignKey("email_metadata.id", ondelete="SET NULL"), nullable=True)

    # Approval tracking
    approval_message_id = Column(String(200))    # WhatsApp message ID
    approved_at = Column(DateTime)
    rejected_at = Column(DateTime)
    executed_at = Column(DateTime)
    execution_result = Column(JSONB)
    failure_reason = Column(Text)
    expires_at = Column(DateTime)                # Auto-expire if no response in 24h

    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("User", back_populates="pending_actions")

    __table_args__ = (
        Index("ix_pending_actions_user_status", "user_id", "status"),
    )


# ─────────────────────────────────────────────
# Audit Logs
# ─────────────────────────────────────────────

class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(UUID(as_uuid=False), primary_key=True, default=gen_uuid)
    user_id = Column(UUID(as_uuid=False), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    action = Column(String(200), nullable=False)
    entity_type = Column(String(100))
    entity_id = Column(String(200))
    details = Column(JSONB, default=dict)
    ip_address = Column(String(45))
    user_agent = Column(String(500))
    status = Column(String(50), default="success")
    created_at = Column(DateTime, default=datetime.utcnow, index=True)

    user = relationship("User", back_populates="audit_logs")
