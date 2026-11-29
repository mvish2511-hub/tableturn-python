"""Seat a party, let it leave, clear the table.
Every refusal is raised here, never in a route.
Every change and its event are one transaction.
"""
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..clock import Clock, minutes_between
from ..errors import (
    AlreadyCleared,
    AlreadyLeft,
    AlreadySeated,
    NoSuchParty,
    NoSuchSeating,
    NoSuchTable,
    NotLeftYet,
    Overtaking,
    TableNotCleared,
    TableTooSmall,
)
from ..ids import party_internal, party_public, seating_internal
from ..models import Branch, DiningTable, Party, Seating
from ..settings import Settings
from . import events


def _party(
    session: Session,
    branch: Branch,
    public_id: str,
) -> Party:
    internal = party_internal(public_id)
    party = session.get(Party, internal) if internal is not None else None

    if party is None or party.branch_id != branch.id:
        raise NoSuchParty(
            f"There is no party {public_id!r} on the {branch.code} list"
        )

    return party


def _table(
    session: Session,
    branch: Branch,
    no: str,
) -> DiningTable:
    table = session.scalar(
        select(DiningTable).where(
            DiningTable.branch_id == branch.id,
            DiningTable.no == no,
        )
    )

    if table is None:
        raise NoSuchTable(
            f"There is no table {no!r} in branch {branch.code}"
        )

    return table


def _seating(
    session: Session,
    branch: Branch,
    public_id: str,
) -> Seating:
    internal = seating_internal(public_id)
    seating = (
        session.get(Seating, internal)
        if internal is not None
        else None
    )

    if seating is None or seating.branch_id != branch.id:
        raise NoSuchSeating(
            f"There is no seating {public_id!r}."
        )

    return seating


def check_upgrade(session: Session, party: Party, table: DiningTable, settings: Settings) -> None:
    """A party may take a table with more seats than covers only as the setting allows — by default, only
    when no waiting party with more covers than this one could be seated at that table."""
    if table.seats <= party.covers or settings.small_party_upgrade == "always":
        return

    if settings.small_party_upgrade == "never":
        raise Overtaking(
            f"{party_public(party.id)} ({party.covers}) may not take {table.no} ({table.seats} seats): "
            f"smaller parties never take a larger table"
        )

    larger = session.scalar(
        select(Party)
        .where(
            Party.branch_id == party.branch_id, Party.state == "waiting", Party.id != party.id,
            Party.covers > party.covers, Party.covers <= table.seats,
        )
        .order_by(Party.joined_at, Party.id)
        .limit(1)
    )
    if larger is not None:
        raise Overtaking(
            f"{party_public(larger.id)} ({larger.covers}) is waiting and fits {table.no}; seat them first",
            must_seat_first=party_public(larger.id),
        )


def seat(
    session: Session,
    branch: Branch,
    party_public_id: str,
    table_no: str,
    clock: Clock,
    settings: Settings,
) -> Seating:
    # Check preconditions in order:
    # cleared, fits, then the fairness rule.
    party = _party(session, branch, party_public_id)
    table = _table(session, branch, table_no)

    if party.state != "waiting":
        raise AlreadySeated(
            f"{party_public(party.id)} is already seated "
            f"(state {party.state})"
        )

    if table.current_seating_id is not None:
        current = session.get(Seating, table.current_seating_id)

        if current is None:
            raise NoSuchSeating(
                f"The current seating for table {table.no} does not exist"
            )

        if current.left_at is None:
            raise TableNotCleared(
                f"{table.no} is occupied by "
                f"{party_public(current.party_id)}"
            )

        raise TableNotCleared(
            f"{table.no} has not been cleared since "
            f"{party_public(current.party_id)} left"
        )

    if table.seats < party.covers:
        raise TableTooSmall(
            f"{table.no} seats {table.seats}; "
            f"the party has {party.covers} covers"
        )

    check_upgrade(session, party, table, settings)

    now = clock.now()

    try:
        seating = Seating(
            branch_id=branch.id,
            party_id=party.id,
            table_id=table.id,
            seated_at=now,
        )

        session.add(seating)
        session.flush()

        table.current_seating_id = seating.id
        party.state = "seated"
        party.waited_minutes = minutes_between(party.joined_at, now)

        events.record(
            session,
            branch,
            party.id,
            "seated",
            now,
            {
                "table": table.no,
                "waited_minutes": party.waited_minutes,
            },
            seating_id=seating.id,
        )

        session.commit()
        session.refresh(seating)
        return seating

    except Exception:
        session.rollback()
        raise


def leave(
    session: Session,
    branch: Branch,
    seating_public_id: str,
    clock: Clock,
) -> Seating:
    seating = _seating(session, branch, seating_public_id)

    if seating.left_at is not None:
        raise AlreadyLeft(
            f"{seating_public_id} left at "
            f"{seating.left_at:%H:%M}"
        )

    now = clock.now()

    try:
        party = session.get(Party, seating.party_id)

        if party is None:
            raise NoSuchParty(
                f"There is no party for seating {seating_public_id}"
            )

        seating.left_at = now
        party.state = "left"

        events.record(
            session,
            branch,
            seating.party_id,
            "left",
            now,
            seating_id=seating.id,
        )

        session.commit()
        session.refresh(seating)
        return seating

    except Exception:
        session.rollback()
        raise


def clear(
    session: Session,
    branch: Branch,
    seating_public_id: str,
    clock: Clock,
) -> tuple[Seating, DiningTable]:
    seating = _seating(session, branch, seating_public_id)

    if seating.left_at is None:
        raise NotLeftYet(
            f"{seating_public_id}: the party has not left; "
            "clear comes after leave"
        )

    if seating.cleared_at is not None:
        raise AlreadyCleared(
            f"{seating_public_id} was cleared at "
            f"{seating.cleared_at:%H:%M}"
        )

    table = session.get(DiningTable, seating.table_id)

    if table is None:
        raise NoSuchTable(
            f"The table for seating {seating_public_id} does not exist"
        )

    party = session.get(Party, seating.party_id)

    if party is None:
        raise NoSuchParty(
            f"There is no party for seating {seating_public_id}"
        )

    now = clock.now()

    try:
        seating.cleared_at = now
        seating.turn_minutes = minutes_between(
            seating.seated_at,
            seating.left_at,
        )

        table.current_seating_id = None
        table.cleared_at = now
        party.state = "cleared"

        events.record(
            session,
            branch,
            seating.party_id,
            "cleared",
            now,
            {
                "turn_minutes": seating.turn_minutes,
            },
            seating_id=seating.id,
        )

        session.commit()
        session.refresh(seating)
        session.refresh(table)

        return seating, table

    except Exception:
        session.rollback()
        raise
