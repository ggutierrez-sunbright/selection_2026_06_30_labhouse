"""matcher tables: parsed click fingerprints + the append-only attribution decision log (verdict + edges).

kept separate from the raw ingest tables (models.py): raw stays immutable, and the verdict is not patched
in place either. a late click that changes attribution (organic -> web) appends a new decision row,
newest wins, so the full history survives. these register on the same Base, so alembic autogen picks them
up (imported in alembic/env.py).
"""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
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

    the coarse candidate-lookup key is (platform, os_major, event_ts):
    an install pulls a small candidate pile with a range scan on that index, then the strategies score each
    bots are stored (for audit purposes) with is_bot=True and excluded from candidate queries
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

    kept as its own table (not rebuilt from raw_installs on every read) so a late click looking for installs
    gets the same candidate index the forward path has: (platform, os_major, event_ts)
    the verdict lives separately on the InstallAttribution log, so this row stays immutable like the click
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
    """append-only decision log: one row per verdict decision for an install, newest wins

    a late click re-attributes by APPENDING a superseding row, never patching in place
    full decision history stored, replay reproduces the same append sequence rather than depending on mutation order
    the current verdict for an install is the latest row by id
    no row at all means PENDING (an install not yet processed)
    so PENDING is never stored

    zero edges is not the same as 'not processed':
    organic stores a decision row with no edges, PENDING stores nothing
    so the verdict is explicit on the row, not inferred from edge count

    the decision's qualifying edges hang off attribution_id, frozen with the decision that produced them
    """

    __tablename__ = "install_attributions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    install_id: Mapped[str] = mapped_column(ForeignKey("raw_installs.install_id"))
    verdict: Mapped[Verdict] = mapped_column(Enum(Verdict, native_enum=False, length=16))
    winning_click_id: Mapped[str | None] = mapped_column(ForeignKey("raw_clicks.click_id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # latest-decision lookup: (install_id, id) btree, scanned backward for ORDER BY id DESC LIMIT 1.
    __table_args__ = (Index("ix_install_attr_latest", "install_id", "id"),)


class AttributionEdge(Base):
    """one scored click candidate, frozen to the decision (attribution_id) that produced it

    edges belong to a decision, not to the install: a re-attribution appends a new decision
    with its own fresh edge set, so edges are never deleted or rewritten
    they stay pinned to the verdict that scored them. the current verdict's edges are those of the latest decision

    one edge -> web, many -> ambiguous, zero -> organic; the winner is recorded (is_winner)
    not re-derived by every reader.
    """

    __tablename__ = "attribution_edges"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    attribution_id: Mapped[int] = mapped_column(ForeignKey("install_attributions.id"), index=True)
    click_id: Mapped[str] = mapped_column(ForeignKey("raw_clicks.click_id"))
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3))
    is_winner: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (UniqueConstraint("attribution_id", "click_id", name="uq_edge_attribution_click"),)


class ClickClaim(Base):
    """current ownership of a click under first-claim-wins exclusivity: a click credits at most one
    install. one real ad click drove at most one device, so letting a click win several installs
    over-attributes web (measured ~2x on the sample), and each falsely-web install forwards its own
    distinct events, which network dedupe does not catch.

    the install_attributions log is append-only history; this table is the mutable projection that
    enforces the one-click-one-install invariant atomically. a claim is INSERT ... ON CONFLICT on the
    click_id primary key, so the first install to settle web on a click keeps it. a verdict that later
    moves off a click releases the row, freeing it for another install.
    """

    __tablename__ = "click_claims"

    click_id: Mapped[str] = mapped_column(ForeignKey("raw_clicks.click_id"), primary_key=True)
    install_id: Mapped[str] = mapped_column(ForeignKey("raw_installs.install_id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
