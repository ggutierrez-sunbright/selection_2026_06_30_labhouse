"""matcher tables: parsed click fingerprints + the attribution result (verdict + edges).

kept separate from the raw ingest tables (models.py): raw stays immutable, the verdict
mutates (organic -> web on a late click), so it lives on its own row. these register on
the same Base, so alembic autogen picks them up (imported in alembic/env.py).
"""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Index, Integer, Numeric, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from ..models import Base


class Platform(StrEnum):
    IOS = "ios"
    ANDROID = "android"
    OTHER = "other"  # desktop / crawler / anything that can't match a mobile install


class Verdict(StrEnum):
    PENDING = "pending"  # not matched yet
    WEB = "web"  # one click clearly won
    ORGANIC = "organic"  # no click good enough
    AMBIGUOUS = "ambiguous"  # several clicks too close to call


class ClickFingerprint(Base):
    """a click after UA parsing + normalization, ready to match.

    the coarse candidate-lookup key is (platform, os_major, event_ts): an install pulls a
    small candidate pile with a range scan on that index, then the strategies score each.
    bots are stored with is_bot=True and excluded from candidate queries (audit, not loss).
    """

    __tablename__ = "click_fingerprints"

    click_id: Mapped[str] = mapped_column(ForeignKey("raw_clicks.click_id"), primary_key=True)
    event_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    platform: Mapped[str | None] = mapped_column(String)
    os_family: Mapped[str | None] = mapped_column(String)
    os_version: Mapped[str | None] = mapped_column(String)  # normalized, e.g. "26.3.1"
    os_major: Mapped[int | None] = mapped_column(Integer)
    device_brand: Mapped[str | None] = mapped_column(String)  # normalized lower, e.g. "samsung"
    device_model: Mapped[str | None] = mapped_column(String)  # normalized lower, e.g. "sm-s938u"
    ip: Mapped[str | None] = mapped_column(String)
    is_bot: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (Index("ix_click_fp_lookup", "platform", "os_major", "event_ts"),)


class InstallFingerprint(Base):
    """an install after normalization, ready to match. mirror of ClickFingerprint.

    kept as its own table (not rebuilt from raw_installs on every read) so the backward
    path - a late click looking for installs it could revise - gets the same coarse
    candidate index the forward path has: (platform, os_major, event_ts). the mutable
    verdict lives separately on InstallAttribution, so this row stays immutable like the click.
    """

    __tablename__ = "install_fingerprints"

    install_id: Mapped[str] = mapped_column(ForeignKey("raw_installs.install_id"), primary_key=True)
    event_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    platform: Mapped[str | None] = mapped_column(String)
    os_family: Mapped[str | None] = mapped_column(String)
    os_version: Mapped[str | None] = mapped_column(String)  # normalized, e.g. "26.3.1"
    os_major: Mapped[int | None] = mapped_column(Integer)
    device_brand: Mapped[str | None] = mapped_column(String)  # normalized lower, e.g. "samsung"
    device_model: Mapped[str | None] = mapped_column(String)  # normalized lower, e.g. "sm-s938u"
    ip: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (Index("ix_install_fp_lookup", "platform", "os_major", "event_ts"),)


class InstallAttribution(Base):
    """the mutable verdict for one install. one row per install, 1:1 with raw_installs.

    zero edges is not the same as 'not processed', so the verdict is explicit here rather
    than inferred from edge count (DESIGN_NOTES section 3).
    """

    __tablename__ = "install_attributions"

    install_id: Mapped[str] = mapped_column(ForeignKey("raw_installs.install_id"), primary_key=True)
    verdict: Mapped[Verdict] = mapped_column(Enum(Verdict, native_enum=False, length=16), default=Verdict.PENDING)
    winning_click_id: Mapped[str | None] = mapped_column(ForeignKey("raw_clicks.click_id"))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AttributionEdge(Base):
    """one scored click<->install candidate. many-to-many: a late click just adds an edge.

    one edge -> web, many -> ambiguous, zero -> organic; the winner is recorded (is_winner)
    not re-derived by every reader.
    """

    __tablename__ = "attribution_edges"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    install_id: Mapped[str] = mapped_column(ForeignKey("raw_installs.install_id"), index=True)
    click_id: Mapped[str] = mapped_column(ForeignKey("raw_clicks.click_id"))
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3))
    is_winner: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (UniqueConstraint("install_id", "click_id", name="uq_edge_install_click"),)
