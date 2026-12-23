# app/infrastructure/models.py
from sqlalchemy import Column, Integer, String, Text, Boolean, DateTime, ForeignKey, JSON, UniqueConstraint, Index, func, CheckConstraint, Float
from sqlalchemy.orm import relationship, backref
from datetime import datetime, timezone
from infrastructure.db.session import Base
from sqlalchemy.dialects.postgresql import JSONB


# Queue

class QueueItem(Base):
    __tablename__ = "queue_items"

    id = Column(Integer, primary_key=True)

    group_id = Column(
        Integer,
        ForeignKey("groups.id", ondelete="CASCADE"),
        nullable=False,
        index=True
    )

    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True
    )

    # 0 = proposal, 1 = comment
    item_type = Column(Integer, nullable=False)

    # proposal_id or comment_id
    item_id = Column(Integer, nullable=False)

    consumed = Column(Boolean, default=False, nullable=False)

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    user = relationship("User")
    group = relationship("Group")

    def __repr__(self):
        return (
            f"<QueueItem id={self.id} u={self.user_id} "
            f"type={self.item_type} item={self.item_id} consumed={self.consumed}>"
        )

# ----------------------------
# User
# ----------------------------
class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    username = Column(String(200), nullable=True)
    telegram_id = Column(String(64), nullable=True, index=True)
    other_id = Column(String(64), nullable=True, index=True)
    prefs = Column(JSONB, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    active_fractal_id = Column(Integer)

    # Private relationships 
    """
    fractal_memberships = relationship("FractalMember", back_populates="_user")
    _group_memberships = relationship("GroupMember", back_populates="_user")
    _proposals_created = relationship("Proposal", back_populates="_creator")
    _proposal_votes = relationship("ProposalVote", back_populates="_voter")
    _comments = relationship("Comment", back_populates="_user")
    _comment_votes = relationship("CommentVote", back_populates="_voter")
    _representative_positions = relationship("RepresentativeSelection", back_populates="_representative")
"""

# ----------------------------
# Fractal
# ----------------------------
class Fractal(Base):
    __tablename__ = "fractals"
    id = Column(Integer, primary_key=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    start_date = Column(DateTime(timezone=True), nullable=False)
    status = Column(String(50), default="waiting")
    settings = Column(JSONB, default=dict)
    created_at = Column(DateTime(timezone=True), default=func.now())
    meta = Column(JSON, default=dict)
    # Public id in invite links (/m/<slug>); numeric ids stay internal.
    # NULL only for rows created before the column existed (backfilled on start).
    slug = Column(String(16), unique=True, index=True, nullable=True)
    # The person who set up the meeting (nullable: older fractals have none).
    host_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    # Private relationships
    """
    _members = relationship("FractalMember", back_populates="_fractal")
    _rounds = relationship("Round", back_populates="_fractal")
    _proposals = relationship("Proposal", back_populates="_fractal")
    _groups = relationship("Group", back_populates="_fractal")
"""


class FractalMember(Base):
    __tablename__ = "fractal_members"
    id = Column(Integer, primary_key=True)
    fractal_id = Column(Integer, ForeignKey("fractals.id"), index=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True)
    joined_at = Column(DateTime(timezone=True), default=func.now())
    left_at = Column(DateTime(timezone=True), nullable=True)
    role = Column(String(50), default="member")
    # signed_up (default) | confirmed (checked in) | declined | no_show
    # Only `confirmed` members are sorted into Circles.
    status = Column(String(20), default="signed_up", server_default="signed_up", nullable=False)
    confirmed_at = Column(DateTime(timezone=True), nullable=True)

"""
    # Private relationships
    _fractal = relationship("Fractal", back_populates="_members")
    _user = relationship("User", back_populates="_fractal_memberships")
"""

# ----------------------------
# Round
# ----------------------------
class Round(Base):
    __tablename__ = "rounds"
    id = Column(Integer, primary_key=True)
    fractal_id = Column(Integer, ForeignKey("fractals.id"), index=True)
    level = Column(Integer, default=0)
    started_at = Column(DateTime(timezone=True), nullable=True)
    ended_at = Column(DateTime(timezone=True), nullable=True)
    status = Column(String(50), default="open")
"""
    _fractal = relationship("Fractal", back_populates="_rounds")
    _groups = relationship("Group", back_populates="_round")
    _proposals = relationship("Proposal", back_populates="_round")
"""

# ----------------------------
# Group
# ----------------------------
class Group(Base):
    __tablename__ = "groups"
    id = Column(Integer, primary_key=True)
    round_id = Column(Integer, ForeignKey("rounds.id"), index=True)
    fractal_id = Column(Integer, ForeignKey("fractals.id"), index=True, nullable=False)
    level = Column(Integer, default=0)
    meta = Column(JSONB, default=dict)
    created_at = Column(DateTime(timezone=True), default=func.now())

"""
    _round = relationship("Round", back_populates="_groups")
    _members = relationship("GroupMember", back_populates="_group")
    _proposals = relationship("Proposal", back_populates="_group")
    _representative_selections = relationship("RepresentativeSelection", back_populates="_group")
    _fractal = relationship("Fractal", back_populates="_groups")
"""

class GroupMember(Base):
    __tablename__ = "group_members"
    id = Column(Integer, primary_key=True)
    group_id = Column(Integer, ForeignKey("groups.id"), index=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True)
    joined_at = Column(DateTime(timezone=True), default=func.now())
    left_at = Column(DateTime(timezone=True), nullable=True)
    replaced_by = Column(Integer, nullable=True)
"""
    _group = relationship("Group", back_populates="_members")
    _user = relationship("User", back_populates="_group_memberships")
"""

# ----------------------------
# Proposal
# ----------------------------
class Proposal(Base):
    __tablename__ = "proposals"
    id = Column(Integer, primary_key=True)
    fractal_id = Column(Integer, ForeignKey("fractals.id"), index=True)
    group_id = Column(Integer, ForeignKey("groups.id"), index=True, nullable=True)
    round_id = Column(Integer, ForeignKey("rounds.id"), index=True, nullable=True)
    title = Column(String(300), nullable=False)
    body = Column(Text, nullable=True)
    creator_user_id = Column(Integer, ForeignKey("users.id"))
    type = Column(String(50), default="base")
    meta = Column(JSONB, default=dict)
    created_at = Column(DateTime(timezone=True), default=func.now())
    score_per_level = Column(JSONB, default=list)
    total_score = Column(Float)
"""
    _fractal = relationship("Fractal", back_populates="_proposals")
    _group = relationship("Group", back_populates="_proposals")
    _round = relationship("Round", back_populates="_proposals")
    _creator = relationship("User", back_populates="_proposals_created")
    _comments = relationship("Comment", back_populates="_proposal")
    _votes = relationship("ProposalVote", back_populates="_proposal")
"""

    # ----------------------------
# Comment
# ----------------------------
class Comment(Base):
    __tablename__ = "comments"
    id = Column(Integer, primary_key=True)
    proposal_id = Column(Integer, ForeignKey("proposals.id"), index=True)
    parent_comment_id = Column(Integer, ForeignKey("comments.id"), nullable=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True)
    text = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), default=func.now())
    score_per_level = Column(JSONB, default=list)
    total_score = Column(Float)
    group_id = Column(Integer, ForeignKey("groups.id"), nullable=False)

"""
    _proposal = relationship("Proposal", back_populates="_comments")
    _user = relationship("User", back_populates="_comments")
    _replies = relationship("Comment", backref=backref("_parent", remote_side=[id]))
    _votes = relationship("CommentVote", back_populates="_comment")
"""

# ----------------------------
# ProposalVote
# ----------------------------
class ProposalVote(Base):
    __tablename__ = "proposal_votes"
    id = Column(Integer, primary_key=True)
#    level = Column(Integer, nullable=False)
    proposal_id = Column(Integer, ForeignKey("proposals.id"), index=True)
    voter_user_id = Column(Integer, ForeignKey("users.id"), index=True)
    # The round the vote was cast in: a proposal carried to the next round is
    # scored again from scratch there. NULL for votes from before this column.
    round_id = Column(Integer, ForeignKey("rounds.id"), index=True, nullable=True)
    score = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), default=func.now())

    __table_args__ = (
        Index("uq_proposal_voter_round", "proposal_id", "voter_user_id", "round_id", unique=True),
    )
"""
    _proposal = relationship("Proposal", back_populates="_votes")
    _voter = relationship("User", back_populates="_proposal_votes")
"""

# ----------------------------
# CommentVote
# ----------------------------
class CommentVote(Base):
    __tablename__ = "comment_votes"
    id = Column(Integer, primary_key=True)
#    level = Column(Integer, nullable=False)
    comment_id = Column(Integer, ForeignKey("comments.id"), index=True)
    voter_user_id = Column(Integer, ForeignKey("users.id"), index=True)
    vote = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), default=func.now())
#    votes_per_level = Column(JSONB, default=dict)

    __table_args__ = (UniqueConstraint("comment_id", "voter_user_id", name="uq_comment_voter"),)
"""
    _comment = relationship("Comment", back_populates="_votes")
    _voter = relationship("User", back_populates="_comment_votes")
"""

# ----------------------------
# RepresentativeVote
# ----------------------------
class RepresentativeVote(Base):
    __tablename__ = "representative_votes"
    
    id = Column(Integer, primary_key=True)
    group_id = Column(Integer, ForeignKey("groups.id"), index=True)
    round_id = Column(Integer, ForeignKey("rounds.id"), index=True)  # Add round context
    voter_user_id = Column(Integer, ForeignKey("users.id"), index=True)
    candidate_user_id = Column(Integer, ForeignKey("users.id"), index=True)    
    created_at = Column(DateTime(timezone=True), default=func.now())
    points = Column(Integer, nullable=False)
    
    UniqueConstraint(
        "group_id", "round_id", "voter_user_id", "points", 
        name="unique_vote_per_points"
    ),

# ----------------------------
# RepresentativeSelection
# ----------------------------
class RepresentativeSelection(Base):
    __tablename__ = "representative_selection"
    id = Column(Integer, primary_key=True)
    group_id = Column(Integer, ForeignKey("groups.id"), index=True)
    representative_user_id = Column(Integer, ForeignKey("users.id"))
    created_at = Column(DateTime(timezone=True), default=func.now())
    method = Column(String(80), default="vote")
    seed = Column(Integer, nullable=True)

"""
    _group = relationship("Group", back_populates="_representative_selections")
    _representative = relationship("User", back_populates="_representative_positions")
"""

# ----------------------------
# AuditLog
# ----------------------------
class AuditLog(Base):
    __tablename__ = "audit_log"
    id = Column(Integer, primary_key=True)
    entity_type = Column(String(50))
    entity_id = Column(Integer)
    action = Column(String(50))
    payload = Column(JSONB, default=dict)
    user_id = Column(Integer, nullable=True)
    timestamp = Column(DateTime(timezone=True), default=func.now())


class RoundTree(Base):
    __tablename__ = "round_trees"

    round_id = Column(Integer, ForeignKey("rounds.id"), primary_key=True)
    fractal_id = Column(Integer, ForeignKey("fractals.id"), index=True)
    tree = Column(JSONB, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


# ----------------------------
# Meetings: contacts, notification log, outbox
# ----------------------------
class Contact(Base):
    """A way to reach a person: kind is "email" or "telegram".
    Email contacts are only used for reminders once verified_at is set."""
    __tablename__ = "contacts"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    kind = Column(String(20), nullable=False)
    address = Column(String(320), nullable=False)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # When the last "please confirm" mail went to this (unverified) address. Limits how often a stranger can
    # make us mail a third party: one per hour (meeting_service.may_send_confirmation).
    confirm_mail_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (UniqueConstraint("user_id", "kind", "address", name="uq_contact_user_kind_address"),)


class NotificationLog(Base):
    """One row per message already sent. The unique key is what makes the
    poller safe to run twice: whoever inserts the row first sends the message."""
    __tablename__ = "notification_log"
    id = Column(Integer, primary_key=True)
    fractal_id = Column(Integer, ForeignKey("fractals.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    kind = Column(String(50), nullable=False)
    channel = Column(String(20), nullable=False)
    sent_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint("fractal_id", "user_id", "kind", "channel", name="uq_notification_once"),
    )


class Outbox(Base):
    """Emails written here instead of being sent when SMTP_HOST is empty
    (dev / test mode). sent_at stays NULL for those."""
    __tablename__ = "outbox"
    id = Column(Integer, primary_key=True)
    to_address = Column(String(320), nullable=False)
    subject = Column(String(500), nullable=False)
    body_text = Column(Text, nullable=False)
    body_html = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    sent_at = Column(DateTime(timezone=True), nullable=True)
    error = Column(Text, nullable=True)


class HelpRequest(Base):
    """A person pressed "I'm stuck" in a meeting. The host page lists the recent ones;
    the newest row per person is also what rate-limits the button."""
    __tablename__ = "help_requests"
    id = Column(Integer, primary_key=True)
    fractal_id = Column(Integer, ForeignKey("fractals.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    circle_number = Column(Integer, nullable=True)
    round_level = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
