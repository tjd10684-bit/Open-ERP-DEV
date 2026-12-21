"""Role-protected Master Schedule and Shop Board operations for server workspaces."""

from dataclasses import asdict
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Path, Request, Response

from master_schedule.board_store import BoardStore
from master_schedule.persistence import ScheduleStore

from . import accounts, audit, auth


def register(app: FastAPI) -> None:
    from .app import (
        BoardActionIn, BoardAdvanceIn, BoardAssignmentsIn, BoardCardModel, BoardProposalOut,
        BoardRelocateIn, BoardReviewIn, BoardSnapshotOut, BoardStationIn, BoardStepModel, MachineModel,
        ScheduleCloseIn, ScheduleCommentIn, ScheduleRowOut, ScheduleRowsOut, ScheduleStatusIn,
        ScheduleAutoCloseOut, StaleRecordError, _board_call, database_backend,
    )

    @app.get("/v1/master-schedule/rows")
    def master_schedule_rows(
        response: Response, role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> ScheduleRowsOut:
        rows = ScheduleStore.load_rows(
            include_closed=True,
            include_components=True,
            prepare=database_backend() != "postgresql",
            include_financials=role.schedule_full,
            include_comments=role.schedule_full,
            include_invoice_quantities=role.schedule_full,
        )
        response.headers["Cache-Control"] = "no-store"
        return ScheduleRowsOut(rows=[ScheduleRowOut.from_row(row) for row in rows])

    def _board_rows(role: accounts.AccessRole):
        return ScheduleStore.load_rows(
            include_closed=True,
            include_components=True,
            prepare=database_backend() != "postgresql",
            include_financials=role.schedule_full,
            include_comments=role.schedule_full,
            include_invoice_quantities=role.schedule_full,
        )

    @app.get("/v1/shop-board")
    def shop_board_snapshot(
        response: Response, role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> BoardSnapshotOut:
        def load():
            rows = _board_rows(role)
            stages, cards, machines = BoardStore.load_state(rows)
            return BoardSnapshotOut(
                stages=list(stages),
                cards=[BoardCardModel.from_card(card) for card in cards],
                machines=[MachineModel.from_machine(machine) for machine in machines],
            )

        response.headers["Cache-Control"] = "no-store"
        return _board_call(load)

    @app.post("/v1/shop-board/proposal")
    def shop_board_proposal(
        payload: BoardActionIn, role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> BoardProposalOut:
        source, steps, warning = _board_call(lambda: BoardStore.proposal(payload.card.to_card()))
        return BoardProposalOut(
            source=source, steps=[BoardStepModel(**asdict(step)) for step in steps], warning=warning,
        )

    @app.post("/v1/shop-board/review", status_code=204)
    def shop_board_review(
        payload: BoardReviewIn, request: Request,
        role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> None:
        _board_call(lambda: BoardStore.review(
            payload.card.to_card(), payload.source, [step.to_step() for step in payload.steps],
            before_commit=audit.business_before_commit(request, role, "shop_board.route.review", [payload.card.row.line_id]),
        ))

    @app.post("/v1/shop-board/advance", status_code=204)
    def shop_board_advance(
        payload: BoardAdvanceIn, request: Request,
        role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> None:
        _board_call(lambda: BoardStore.advance(
            payload.card.to_card(), through=payload.through,
            before_commit=audit.business_before_commit(request, role, "shop_board.operations.advance", [payload.card.row.line_id]),
        ))

    @app.post("/v1/shop-board/relocate", status_code=204)
    def shop_board_relocate(
        payload: BoardRelocateIn, request: Request,
        role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> None:
        _board_call(lambda: BoardStore.relocate(
            payload.card.to_card(), payload.station,
            before_commit=audit.business_before_commit(request, role, "shop_board.card.relocate", [payload.card.row.line_id]),
        ))

    @app.post("/v1/shop-board/undo", status_code=204)
    def shop_board_undo(
        payload: BoardActionIn, request: Request,
        role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> None:
        _board_call(lambda: BoardStore.undo(
            payload.card.to_card(),
            before_commit=audit.business_before_commit(request, role, "shop_board.operations.undo", [payload.card.row.line_id]),
        ))

    @app.post("/v1/shop-board/assign-machines", status_code=204)
    def shop_board_assign_machines(
        payload: BoardAssignmentsIn, request: Request,
        role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> None:
        _board_call(lambda: BoardStore.assign_machines(
            payload.card.to_card(), payload.choices,
            before_commit=audit.business_before_commit(request, role, "shop_board.machines.assign", [payload.card.row.line_id]),
        ))

    @app.post("/v1/shop-board/stations", status_code=204)
    def shop_board_add_station(
        payload: BoardStationIn, request: Request,
        role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> None:
        _board_call(lambda: BoardStore.add_station(
            payload.name, before_commit=audit.business_before_commit(request, role, "shop_board.station.create", [payload.name.strip()]),
        ))

    @app.post("/v1/shop-board/history")
    def shop_board_history(
        payload: BoardActionIn, role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> list[str]:
        return _board_call(lambda: BoardStore.history(payload.card.to_card()))

    @app.get("/v1/shop-board/machines")
    def shop_board_machines(
        role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> list[MachineModel]:
        from master_schedule.capacity import CapacityStore

        return _board_call(lambda: [MachineModel.from_machine(machine) for machine in CapacityStore.load()])

    @app.put("/v1/shop-board/machines", status_code=204)
    def shop_board_save_machine(
        payload: MachineModel, request: Request,
        role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> None:
        from master_schedule.capacity import CapacityStore

        _board_call(lambda: CapacityStore.save(
            payload.to_machine(), before_commit=audit.business_before_commit(request, role, "shop_board.machine.save", [payload.entity_id]),
        ))

    machine_id = Annotated[str, Path(min_length=1, max_length=128)]

    @app.get("/v1/shop-board/machines/{entity_id}/assigned-operations")
    def shop_board_assigned_operations(
        entity_id: machine_id, role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> int:
        from master_schedule.capacity import CapacityStore

        return _board_call(lambda: CapacityStore.assigned_operations(entity_id))

    @app.delete("/v1/shop-board/machines/{entity_id}", status_code=204)
    def shop_board_delete_machine(
        entity_id: machine_id, request: Request,
        role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> None:
        from master_schedule.capacity import CapacityStore

        _board_call(lambda: CapacityStore.delete(
            entity_id, before_commit=audit.business_before_commit(request, role, "shop_board.machine.delete", [entity_id]),
        ))

    schedule_line_id = Annotated[str, Path(min_length=1, max_length=128)]

    @app.put("/v1/master-schedule/rows/{line_id}/comment", status_code=204)
    def set_master_schedule_comment(
        payload: ScheduleCommentIn, line_id: schedule_line_id, request: Request,
        role: Annotated[accounts.AccessRole, Depends(auth.require_schedule_full)],
    ) -> None:
        rows = ScheduleStore.load_rows(include_closed=True, include_components=True)
        if not any(row.line_id == line_id for row in rows):
            raise HTTPException(404, "Schedule line not found.")
        ScheduleStore.set_comment(
            line_id, payload.comment,
            before_commit=audit.business_before_commit(request, role, "master_schedule.comment.update", [line_id]),
        )

    @app.put("/v1/master-schedule/rows/{line_id}/manual-status", status_code=204)
    def set_master_schedule_status(
        payload: ScheduleStatusIn, line_id: schedule_line_id, request: Request,
        role: Annotated[accounts.AccessRole, Depends(auth.require_schedule_full)],
    ) -> None:
        try:
            ScheduleStore.set_manual_status(
                line_id, payload.manual_status, expected=payload.expected,
                before_commit=audit.business_before_commit(request, role, "master_schedule.status.update", [line_id]),
            )
        except StaleRecordError as error:
            raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.post("/v1/master-schedule/close", status_code=204)
    def close_master_schedule_lines(
        payload: ScheduleCloseIn, request: Request,
        role: Annotated[accounts.AccessRole, Depends(auth.require_schedule_full)],
    ) -> None:
        try:
            ScheduleStore.close_confirmed_lines(
                payload.line_ids, before_commit=audit.business_before_commit(
                    request, role, "master_schedule.lines.close", payload.line_ids,
                ),
            )
        except StaleRecordError as error:
            raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.post("/v1/master-schedule/rows/{line_id}/reopen", status_code=204)
    def reopen_master_schedule_line(
        line_id: schedule_line_id, request: Request,
        role: Annotated[accounts.AccessRole, Depends(auth.require_schedule_full)],
    ) -> None:
        try:
            ScheduleStore.reopen_confirmed_line(
                line_id, before_commit=audit.business_before_commit(request, role, "master_schedule.line.reopen", [line_id]),
            )
        except StaleRecordError as error:
            raise HTTPException(409, {"error": "stale", "message": str(error)}) from error

    @app.post("/v1/master-schedule/auto-close")
    def auto_close_paid_lines(
        request: Request, role: Annotated[accounts.AccessRole, Depends(auth.require_schedule_full)],
    ) -> ScheduleAutoCloseOut:
        return ScheduleAutoCloseOut(line_ids=ScheduleStore.auto_close_paid_lines(
            audit=lambda line_ids: audit.business_before_commit(
                request, role, "master_schedule.lines.auto_close", line_ids,
            ),
        ))
