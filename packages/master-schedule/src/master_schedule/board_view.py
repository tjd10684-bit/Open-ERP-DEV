"""Kanban cards and a read-only shop-floor view of the same reviewed routes."""

from __future__ import annotations

import tkinter as tk
import hashlib
from dataclasses import replace
from datetime import date
from tkinter import messagebox, simpledialog, ttk

from invoicing.document_packet import DocumentPart, collect_documents
from po_builder.persistence import PurchaseOrderStore
from qms_common.document_store import current_document_root
from qms_common.documents import open_file
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton
from qms_common.theme import add_theme_listener, palette
from job_traveler.persistence import JobStore

from .board_model import BoardCard, estimated_minutes, station_loads
from .board_store import BoardStore
from .schedule_model import ScheduleRow
from .capacity import (MachineLoad, assigned_machine, capacity_indicator, capacity_text, has_machine_choice,
                       machine_indicator, machine_loads, station_machines)
from .capacity_view import MachineCapacityDialog


def work_center_color(station: str) -> str:
    colors = {
        "New": "#526170", "Material": "#76551b", "Saw": "#246b45",
        "Lathe": "#235fa0", "Mill": "#7546a0", "Outsource": "#9a451c",
        "Inspection": "#126b75", "Complete": "#356331", "Delivered": "#575757",
    }
    if station in colors:
        return colors[station]
    custom = ("#8a365b", "#435b94", "#626821", "#7d4a36", "#376d61", "#64508c")
    index = int.from_bytes(hashlib.sha256(station.casefold().encode("utf-8")).digest()[:2], "big")
    return custom[index % len(custom)]


def _operation_label(step) -> str:
    return f"Op {step.operation_number} | {step.station} - {step.op_type}"


class FinishThroughDialog:
    """Pick the operation a card moves to; every operation before it is marked finished."""

    def __init__(self, parent: tk.Misc, card: BoardCard, choose) -> None:
        self.dialog = dialog = tk.Toplevel(parent)
        dialog.title("Finish through")
        dialog.transient(parent)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(body, text=f"Now at {_operation_label(card.current)}").pack(anchor=tk.W)
        ttk.Label(body, text="Click where the card goes next. The operations before it are marked finished.",
                  style="Hint.TLabel").pack(anchor=tk.W, pady=(2, 10))

        def pick(target: int) -> None:
            dialog.destroy()
            choose(target)

        self.choices: dict[str, ttk.Button] = {}
        targets = [(_operation_label(card.steps[index]), index)
                   for index in range(card.current_index + 1, len(card.steps))]
        targets.append(("Complete - all operations finished", len(card.steps)))
        for label, target in targets:
            button = ttk.Button(body, text=label, command=lambda t=target: pick(t))
            button.pack(fill=tk.X, pady=2)
            self.choices[label] = button
        ttk.Button(body, text="Cancel", command=dialog.destroy).pack(anchor=tk.E, pady=(10, 0))
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        center_window(dialog, parent)
        dialog.grab_set()
        next(iter(self.choices.values())).focus_set()

def _station_badge(parent, text: str, station: str, *, large: bool = False):
    return tk.Label(parent, text=text, background=work_center_color(station), foreground="#ffffff",
                    font=("", 18 if large else 11, "bold"), padx=8, pady=4,
                    anchor=tk.W, justify=tk.LEFT, wraplength=260 if large else 210)


class ShopBoard(ttk.Frame):
    def __init__(self, parent, refresh, open_job) -> None:
        super().__init__(parent, padding=(0, 8, 0, 0))
        self.refresh_callback = refresh
        self.open_job = open_job
        self.cards: list[BoardCard] = []
        self.stages: tuple[str, ...] = ()
        self.machines = []
        self._cached_cards = None
        self.readonly = tk.BooleanVar(self, value=False)
        self.show_delivered = tk.BooleanVar(self, value=False)
        self.show_shipped = self.show_delivered
        self.selected: BoardCard | None = None
        self._drag = None
        self._display = None
        controls = ttk.Frame(self)
        controls.pack(fill=tk.X)
        ttk.Checkbutton(controls, text="Read-only", variable=self.readonly, command=self.render).pack(side=tk.LEFT)
        ttk.Checkbutton(controls, text="Show delivered", variable=self.show_delivered, command=self.render).pack(side=tk.LEFT)
        ttk.Button(controls, text="Shop-floor Display...", command=self.open_display).pack(side=tk.LEFT, padx=8)
        self.add_column_button = ttk.Button(controls, text="Add Work Center...", command=self.add_station)
        self.add_column_button.pack(side=tk.LEFT)
        self.capacity_button = ttk.Button(controls, text="Machine Capacity...", command=self.machine_capacity)
        self.capacity_button.pack(side=tk.LEFT, padx=8)
        self.notice = ttk.Label(self, text="", wraplength=1000, style="Hint.TLabel")
        self.notice.pack(fill=tk.X, pady=6)
        area = ttk.Frame(self)
        area.pack(fill=tk.BOTH, expand=True)
        area.columnconfigure(0, weight=1)
        area.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(area, highlightthickness=0)
        horizontal = ttk.Scrollbar(area, orient=tk.HORIZONTAL, command=self.canvas.xview)
        self.canvas.configure(xscrollcommand=horizontal.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        horizontal.grid(row=1, column=0, sticky="ew")
        self.columns = ttk.Frame(self.canvas)
        self._window = self.canvas.create_window(0, 0, anchor=tk.NW, window=self.columns)
        self.columns.bind("<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._resize)
        self.actions = ttk.Frame(self)
        self.actions.pack(fill=tk.X, pady=(8, 0))
        self.buttons = {}
        for index, (text, command) in enumerate((
            ("Review Route...", self.review_route), ("Start / Finish & Move Next", self.advance),
            ("Finish through...", self.finish_through), ("Move Only...", self.relocate),
            ("Reopen Last Operation", self.undo), ("Documents...", self.documents),
            ("Job Builder...", self.job), ("History...", self.history),
        )):
            button = ttk.Button(self.actions, text=text, command=command)
            button.grid(row=index // 4, column=index % 4, sticky="ew", padx=(0, 4), pady=2)
            self.actions.columnconfigure(index % 4, weight=1)
            self.buttons[text] = button
        self.detail = ttk.Label(self, text="Select a card.", wraplength=1000)
        self.detail.pack(fill=tk.X, pady=(4, 0))
        add_theme_listener(self, lambda _colors: self.render())

    def _resize(self, event) -> None:
        self.canvas.itemconfigure(self._window, height=max(1, event.height))

    def invalidate(self) -> None:
        self._cached_cards = None

    def set_rows(self, rows: list[ScheduleRow], *, reload: bool = True,
                 source_rows: list[ScheduleRow] | None = None) -> None:
        try:
            if reload or self._cached_cards is None:
                self.stages, cards, self.machines = BoardStore.load_state(
                    rows if source_rows is None else source_rows
                )
                self._cached_cards = {card.row.line_id: card for card in cards}
            visible_ids = {row.line_id for row in rows}
            self.cards = [self._cached_cards[row.line_id] for row in rows if row.line_id in self._cached_cards]
            if not any(row.is_component_job for row in (rows if source_rows is None else source_rows)):
                self.cards.extend(
                    card for card in self._cached_cards.values()
                    if card.row.is_component_job and card.row.root_line_id in visible_ids
                    and card.row.line_id not in visible_ids
                )
        except (RuntimeError, OSError, ValueError) as error:
            self.cards = []
            self.machines = []
            self.invalidate()
            self.selected = None
            self.render()
            messagebox.showerror("Shop Board", f"Could not load the board:\n{error}", parent=self)
            return
        selected_id = self.selected.row.line_id if self.selected else None
        self.selected = next((card for card in self.cards if card.row.line_id == selected_id), None)
        self.render()

    def render(self) -> None:
        if not hasattr(self, "columns"):
            return
        self.canvas.configure(background=palette()["bg"])
        self._drag = None
        for child in self.columns.winfo_children():
            child.destroy()
        shown = [card for card in self.cards if self.show_delivered.get() or card.location != "Delivered"]
        loads = station_loads(self.cards, self.stages)
        self._column_widgets = {}
        self._card_labels = {}
        for col, stage in enumerate(self.stages):
            box = ttk.Frame(self.columns, padding=4)
            box.grid(row=0, column=col, sticky="nsew")
            self._column_widgets[stage] = box
            cards = [card for card in shown if card.location == stage]
            _station_badge(box, f"{stage} ({len(cards)})", stage).pack(fill=tk.X)
            load = loads[stage]
            ttk.Label(box, text=(
                f"Here {load.here_minutes / 60:.1f} h"
                f"{' + ? (' + str(load.here_unknown) + ')' if load.here_unknown else ''}\n"
                f"Upcoming {load.upcoming_minutes / 60:.1f} h"
                f"{' + ? (' + str(load.upcoming_unknown) + ')' if load.upcoming_unknown else ''}"
            )).pack(anchor=tk.W, pady=(0, 4))
            if stage not in ("New", "Complete", "Delivered"):
                ttk.Label(box, text=capacity_text(self.machines, stage, date.today()),
                          wraplength=225, style="Hint.TLabel").pack(anchor=tk.W, pady=(0, 4))
                self._capacity_bar(box, stage, load)
                self._machine_bars(box, stage)
            body = ttk.Frame(box)
            body.pack(fill=tk.BOTH, expand=True)
            scroller = tk.Canvas(body, width=225, highlightthickness=0, background=palette()["bg"])
            bar = ttk.Scrollbar(body, orient=tk.VERTICAL, command=scroller.yview)
            scroller.configure(yscrollcommand=bar.set)
            scroller.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            bar.pack(side=tk.RIGHT, fill=tk.Y)
            content = ttk.Frame(scroller)
            window = scroller.create_window(0, 0, anchor=tk.NW, window=content)
            content.bind("<Configure>", lambda _e, canvas=scroller: canvas.configure(scrollregion=canvas.bbox("all")))
            scroller.bind("<Configure>", lambda e, canvas=scroller, win=window: canvas.itemconfigure(win, width=e.width))
            scroller.bind("<MouseWheel>", lambda e, canvas=scroller: canvas.yview_scroll(-int(e.delta / 120), "units"))
            for card in cards:
                self._draw_card(content, card, scroller)
        self.columns.rowconfigure(0, weight=1)
        missing = sum(not card.route_ready for card in self.cards)
        warnings = sum(bool(card.warning) for card in self.cards)
        self.notice.configure(text=(
            f"{len(shown)} cards | {missing} routes need review | {warnings} changed/blocked routes. "
            "Hours = estimated minutes/piece x ordered quantity, not measured hours or arrival dates. "
            "? = unknown or blocked operations. Complete source routes freeze automatically on first move. "
            "Loads include all filtered open cards, even hidden delivered cards."
            " Bars compare filtered queued work with one week's shop capacity, not scheduled utilization."
            " To deliver: finish/review the route, use Schedule > Open in Invoice Builder..., then move to Delivered."
        ))
        self._selection_changed()
        if self._display is not None and self._display.winfo_exists():
            self._render_display()

    def _capacity_bar(self, parent, stage, load, large=False) -> None:
        indicator = capacity_indicator(self.machines, stage, load)
        self._draw_bar(parent, indicator, 260 if large else 215, 12, ("", 12) if large else ("", 9))

    @staticmethod
    def _draw_bar(parent, indicator, width, height, font, tag="fill") -> None:
        colors = palette()
        color = {"available": colors["success"], "near": "#b8860b",
                 "over": colors["warning"], "unknown": colors["hint"]}[indicator.status]
        bar = tk.Canvas(parent, width=width, height=height, highlightthickness=0,
                        background=colors["field"])
        bar.pack(anchor=tk.W, pady=(4, 2))
        bar.create_rectangle(0, 0, width * indicator.fraction, height, fill=color, outline="", tags=tag)
        ttk.Label(parent, text=indicator.text, wraplength=width, font=font).pack(anchor=tk.W, pady=(0, 6))

    def _machine_bars(self, parent, stage, large=False) -> None:
        """Per-machine queue bars, shown only where a type has a choice of machines."""
        if not has_machine_choice(self.machines, stage):
            return
        loads = machine_loads(self.cards, self.machines).get(stage, {})
        width, font = (240, ("", 11)) if large else (195, ("", 8))
        frame = ttk.Frame(parent, padding=(12 if large else 10, 0, 0, 0))
        frame.pack(anchor=tk.W, fill=tk.X)
        for machine in station_machines(self.machines, stage):
            self._draw_bar(frame, machine_indicator(machine, loads.get(machine.entity_id, MachineLoad())),
                           width, 6, font, tag="machine")
        pool = loads.get("")
        if pool is not None and (pool.minutes or pool.unknown):
            ttk.Label(frame, text=f"Unassigned: {round(pool.minutes / 60, 1):g} h"
                      + (f" + {pool.unknown} unknown" if pool.unknown else ""),
                      wraplength=width, font=font, style="Hint.TLabel").pack(anchor=tk.W, pady=(0, 6))

    def _card_text(self, card: BoardCard) -> str:
        row = card.row
        current = card.current
        progress = sum(step.completed for step in card.steps)
        operation = (f"Op {current.operation_number}: {current.op_type}\n{current.description}"
                     if current else "Route finished" if card.reviewed else "No operations")
        if current and has_machine_choice(self.machines, current.station):
            machine = assigned_machine(current, self.machines)
            operation += f"\nMachine: {machine.name if machine else 'any (unassigned)'}"
        invoice = f"\n{card.invoice_text}" if card.location == "Complete" and card.steps and current is None else ""
        return (f"{row.display_number} | {row.customer}\n"
                + (f"Component of {row.assembly_context}\n" if row.is_component_job else "")
                + f"Qty {row.quantity} | Due {row.due_date or '?'}\n{operation}\n"
                + f"{progress}/{len(card.steps)} operations finished{invoice}"
                + (f"\n{row.readiness} (informational)" if row.readiness else "")
                + (f"\n! {card.warning}" if card.warning else ""))

    @staticmethod
    def _card_header(parent, card: BoardCard, *, large: bool = False):
        index = card.current_index
        station = (card.steps[index + 1].station if index is not None and index + 1 < len(card.steps)
                   else "Complete" if index is not None else card.location)
        return _station_badge(parent, f"{card.row.part_number} Rev {card.row.revision or '-'}",
                              station, large=large)

    @staticmethod
    def _card_warning(card: BoardCard) -> bool:
        late = card.row.days_until_due(date.today())
        return bool(card.warning) or (
            late is not None and late < 0 and card.location not in ("Complete", "Delivered")
        )

    @staticmethod
    def _card_color(card: BoardCard) -> str:
        colors = palette()
        return (colors["warning"] if ShopBoard._card_warning(card)
                else colors["success"] if card.delivery_ready else colors["fg"])

    def _draw_card(self, parent, card: BoardCard, canvas) -> None:
        colors = palette()
        warning = self._card_warning(card)
        selected = self.selected is not None and self.selected.row.line_id == card.row.line_id
        color = self._card_color(card)
        container = tk.Frame(parent, background=colors["field"], relief=tk.SOLID,
                             borderwidth=2 if selected else 1, highlightbackground=color,
                             highlightcolor=color, highlightthickness=2 if warning or card.delivery_ready else 0)
        container.pack(fill=tk.X, pady=4)
        header = self._card_header(container, card)
        header.pack(fill=tk.X)
        label = tk.Label(
            container, text=self._card_text(card), justify=tk.LEFT, anchor=tk.NW,
            wraplength=210, padx=8, pady=8, borderwidth=0,
            background=colors["select_bg"] if selected else colors["field"],
            foreground=colors["select_fg"] if selected else color,
            cursor="hand2",
        )
        label.pack(fill=tk.X)
        self._card_labels[card.row.line_id] = (label, card)
        widgets = [label, header]
        for widget in widgets:
            widget.bind("<ButtonPress-1>", lambda e, item=card: self._press(e, item))
            widget.bind("<ButtonRelease-1>", self._release)
            widget.bind("<Double-1>", lambda _e, item=card: self._open_card_documents(item))
            widget.bind("<Button-3>", lambda e, item=card: self._card_menu(e, item))
            widget.bind("<MouseWheel>", lambda e: canvas.yview_scroll(-int(e.delta / 120), "units"))

    def _card_menu(self, event, card) -> None:
        self.selected = card
        self._drag = None
        self._selection_changed()
        if getattr(self, "_open_menu", None) is not None:
            self._open_menu.destroy()
        menu = self._open_menu = tk.Menu(self, tearoff=False)
        editable = not self.readonly.get() and not card.row.closed and card.route_ready
        current = card.current
        if current is not None and has_machine_choice(self.machines, current.station):
            machines = tk.Menu(menu, tearoff=False)
            chosen = assigned_machine(current, self.machines)
            machines.choice = tk.StringVar(machines, value=chosen.entity_id if chosen else "")
            for machine in (None, *station_machines(self.machines, current.station)):
                machines.add_radiobutton(
                    label=machine.name if machine else "Any machine (unassigned)",
                    value=machine.entity_id if machine else "", variable=machines.choice,
                    command=lambda item=machine: self._run(lambda: BoardStore.assign_machines(
                        card, {card.current_index: item.entity_id if item else ""})),
                )
            menu.add_cascade(label=f"Op {current.operation_number} Machine", menu=machines,
                             state=tk.NORMAL if editable else tk.DISABLED)
        menu.add_command(label="Assign Machines...", command=self.assign_machines,
                         state=tk.NORMAL if editable and self._machine_steps(card) else tk.DISABLED)
        menu.add_separator()
        menu.add_command(label="Documents...", command=self.documents)
        menu.add_command(label="History...", command=self.history)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _machine_steps(self, card) -> list[int]:
        return [index for index, step in enumerate(card.steps)
                if not step.completed and has_machine_choice(self.machines, step.station)]

    def assign_machines(self) -> None:
        card = self.selected
        if card is None or self.readonly.get():
            return
        indexes = self._machine_steps(card)
        if not indexes:
            messagebox.showinfo("Assign Machines", "No unfinished operation is at a work center with more than "
                                "one machine. Add machines in Machine Capacity... first.", parent=self)
            return
        dialog = tk.Toplevel(self)
        dialog.title(f"Assign Machines - {card.row.part_number}")
        dialog.transient(self.winfo_toplevel())
        ttk.Label(dialog, padding=12, wraplength=520, text=(
            "Choose the machine for each unfinished operation. Any = not yet decided; its hours count as "
            "Unassigned under the work-center bar. Progress is not reset."
        )).pack(fill=tk.X)
        grid = ttk.Frame(dialog, padding=(12, 0))
        grid.pack(fill=tk.BOTH, expand=True)
        any_label = "(any)"
        choices: dict[int, tuple[tk.StringVar, dict[str, str]]] = {}
        for row, index in enumerate(indexes):
            step = card.steps[index]
            names = {machine.name: machine.entity_id for machine in station_machines(self.machines, step.station)}
            current = assigned_machine(step, self.machines) if step.machine_id else None
            variable = tk.StringVar(dialog, value=current.name if current else any_label)
            ttk.Label(grid, text=f"Op {step.operation_number}: {step.op_type} ({step.station})",
                      wraplength=320).grid(row=row, column=0, sticky=tk.W, pady=3)
            ttk.Combobox(grid, textvariable=variable, state="readonly", width=24,
                         values=(any_label, *names)).grid(row=row, column=1, sticky=tk.W, padx=8, pady=3)
            choices[index] = (variable, names)

        def save():
            selected = {index: names.get(variable.get(), "") for index, (variable, names) in choices.items()}
            try:
                BoardStore.assign_machines(card, selected)
            except (RuntimeError, OSError, ValueError) as error:
                messagebox.showerror("Assign Machines", str(error), parent=dialog)
                return
            dialog.destroy()
            self.refresh_callback()

        buttons = ttk.Frame(dialog, padding=12)
        buttons.pack(fill=tk.X)
        SaveButton(buttons, text="Save", command=save).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side=tk.RIGHT, padx=8)
        dialog._choices = choices
        dialog._save = save
        self._assign_dialog = dialog
        center_window(dialog)
        dialog.grab_set()

    def _press(self, event, card) -> None:
        self.selected = card
        self._drag = (card, event.x_root, event.y_root)
        self._selection_changed()

    def _release(self, event) -> None:
        drag, self._drag = self._drag, None
        if drag is None or self.readonly.get():
            return
        card, x, y = drag
        if abs(event.x_root - x) + abs(event.y_root - y) < 12:
            return
        for stage, box in self._column_widgets.items():
            if (box.winfo_rootx() <= event.x_root < box.winfo_rootx() + box.winfo_width()
                    and box.winfo_rooty() <= event.y_root < box.winfo_rooty() + box.winfo_height()):
                if stage != card.location:
                    self.drop(card, stage)
                break

    def drop(self, card: BoardCard, stage: str) -> None:
        if self.readonly.get():
            return
        self.selected = card
        if card.can_advance and card.current.station == card.location and stage == card.next_location:
            answer = messagebox.askyesnocancel(
                "Move Job", f"Finish Op {card.current.operation_number} and move to {stage}?\n\n"
                "Yes: finish the operation.\nNo: relocate only; leave it unfinished.\nCancel: do nothing.", parent=self,
            )
            if answer is None:
                return
            self._run(lambda: BoardStore.advance(card) if answer else BoardStore.relocate(card, stage))
        elif messagebox.askokcancel(
            "Relocate Only", f"Move to {stage} without completing any operations?\n"
            "Outstanding work will remain in the load totals.", parent=self,
        ):
            self._run(lambda: BoardStore.relocate(card, stage))

    def _selection_changed(self) -> None:
        card = self.selected
        colors = palette()
        for line_id, (label, item) in getattr(self, "_card_labels", {}).items():
            is_selected = card is not None and card.row.line_id == line_id
            label.configure(background=colors["select_bg"] if is_selected else colors["field"],
                            foreground=colors["select_fg"] if is_selected else self._card_color(item))
            label.master.configure(borderwidth=2 if is_selected else 1)
        mutable = card is not None and not self.readonly.get() and not card.row.closed
        for text, button in self.buttons.items():
            allowed = card is not None if text in ("Documents...", "History...", "Job Builder...") else mutable
            if text == "Job Builder...":
                allowed = card is not None and not self.readonly.get()
            if text == "Start / Finish & Move Next":
                allowed = mutable and card.can_advance
            button.configure(state=tk.NORMAL if allowed else tk.DISABLED)
        self.add_column_button.configure(state=tk.DISABLED if self.readonly.get() else tk.NORMAL)
        self.capacity_button.configure(state=tk.DISABLED if self.readonly.get() else tk.NORMAL)
        self.detail.configure(text="Select a card." if card is None else (
            f"{card.row.display_number} / {card.row.part_number}: {card.location}. "
            + (f"Next action: {'finish' if card.location == card.current.station else 'start / return to'} "
               f"Op {card.current.operation_number} ({card.current.station})." if card.current else "No unfinished operation.")
            + f" {card.invoice_text}"
        ))

    def _run(self, action) -> None:
        if self.readonly.get():
            return
        try:
            action()
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Shop Board", str(error), parent=self)
        self.refresh_callback()

    def review_route(self) -> None:
        card = self.selected
        if card is None or self.readonly.get():
            return
        try:
            source, proposed, warning = BoardStore.proposal(card)
            if warning:
                raise ValueError(warning)
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Review Route", str(error), parent=self)
            return
        # Re-review of an unchanged route starts from the user's station/time overrides.
        steps = card.steps if card.reviewed and source == card.source else proposed
        dialog = tk.Toplevel(self)
        dialog.title(f"Review Route - {card.row.part_number}")
        dialog.transient(self.winfo_toplevel())
        dialog.geometry("860x560")
        text = ("Review work centers and minutes per piece. Blank time = unknown; zero = explicitly no load.\n"
                "Save freezes this route and resets its progress to New. Existing travelers are not changed.")
        ttk.Label(dialog, text=text, wraplength=820).pack(fill=tk.X, padx=12, pady=10)
        table = ttk.Treeview(dialog, columns=("op", "type", "station", "machine", "minutes", "description"),
                             show="headings", selectmode="browse")
        for key, title, width in (("op", "Op", 40), ("type", "Operation", 130), ("station", "Work Center", 110),
                                  ("machine", "Machine", 110), ("minutes", "Min/Piece", 80),
                                  ("description", "Description", 280)):
            table.heading(key, text=title)
            table.column(key, width=width)
        table.pack(fill=tk.BOTH, expand=True, padx=12)
        route = list(steps)
        any_machine = "(any)"

        def machine_name(step):
            found = assigned_machine(step, self.machines)
            return found.name if found else any_machine if has_machine_choice(self.machines, step.station) else ""

        def populate():
            table.delete(*table.get_children())
            for index, step in enumerate(route):
                table.insert("", tk.END, iid=str(index), values=(
                    step.operation_number, step.op_type, step.station or "(choose)", machine_name(step),
                    "?" if step.minutes_each is None else f"{step.minutes_each:g}", step.description,
                ))

        fields = ttk.Frame(dialog, padding=12)
        fields.pack(fill=tk.X)
        station = tk.StringVar(dialog)
        machine = tk.StringVar(dialog)
        minutes = tk.StringVar(dialog)
        ttk.Label(fields, text="Work Center").pack(side=tk.LEFT)
        ttk.Combobox(fields, textvariable=station, state="readonly", width=18, values=tuple(
            name for name in self.stages if name not in ("New", "Complete", "Delivered")
        )).pack(side=tk.LEFT, padx=6)
        machine_label = ttk.Label(fields, text="Machine")
        machine_box = ttk.Combobox(fields, textvariable=machine, state="readonly", width=16)
        minutes_label = ttk.Label(fields, text="Minutes per piece")
        minutes_label.pack(side=tk.LEFT)
        ttk.Entry(fields, textvariable=minutes, width=12).pack(side=tk.LEFT, padx=6)

        def machine_choices(*_args):
            names = [item.name for item in station_machines(self.machines, station.get())]
            if len(names) > 1:
                machine_box.configure(values=(any_machine, *names))
                if machine.get() not in names:
                    machine.set(any_machine)
                machine_label.pack(side=tk.LEFT, before=minutes_label)
                machine_box.pack(side=tk.LEFT, padx=6, before=minutes_label)
            else:
                machine.set(any_machine)
                machine_label.pack_forget()
                machine_box.pack_forget()

        station.trace_add("write", machine_choices)

        def selected(_event=None):
            if table.selection():
                step = route[int(table.selection()[0])]
                current = assigned_machine(step, self.machines) if step.machine_id else None
                machine.set(current.name if current else any_machine)
                station.set(step.station)
                minutes.set("" if step.minutes_each is None else str(step.minutes_each))

        def apply():
            if not table.selection():
                return
            try:
                index = int(table.selection()[0])
                ids = {item.name: item.entity_id for item in station_machines(self.machines, station.get())}
                route[index] = replace(route[index], station=station.get(), minutes_each=estimated_minutes(minutes.get()),
                                       machine_id=ids.get(machine.get(), "") if len(ids) > 1 else "")
                populate()
                table.selection_set(str(index))
            except ValueError as error:
                messagebox.showerror("Route Estimate", str(error), parent=dialog)

        ttk.Button(fields, text="Apply to Operation", command=apply).pack(side=tk.LEFT)
        table.bind("<<TreeviewSelect>>", selected)
        buttons = ttk.Frame(dialog, padding=12)
        buttons.pack(fill=tk.X)

        def save():
            if card.reviewed and not messagebox.askyesno(
                "Reset Progress", "Replace the reviewed route and reset all operation progress?\n"
                "The prior actions remain in History.", parent=dialog,
            ):
                return
            try:
                BoardStore.review(card, source, route)
            except (RuntimeError, OSError, ValueError) as error:
                messagebox.showerror("Review Route", str(error), parent=dialog)
                return
            dialog.destroy()
            self.refresh_callback()

        SaveButton(buttons, text="Save Reviewed Route", command=save).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side=tk.RIGHT, padx=8)
        populate()
        center_window(dialog)
        dialog.grab_set()

    def advance(self) -> None:
        if self.selected:
            self._run(lambda: BoardStore.advance(self.selected))

    def finish_through(self) -> FinishThroughDialog | None:
        card = self.selected
        if card is None or self.readonly.get():
            return None
        if not card.can_advance or card.location != card.current.station:
            messagebox.showinfo("Finish through", "Start / return to the current operation first.", parent=self)
            return None
        return FinishThroughDialog(self, card, lambda target: self._finish_to(card, target))

    def _finish_to(self, card: BoardCard, target: int) -> None:
        """Finish every operation before route step ``target`` (len(steps) means all) and move there."""
        first = card.steps[card.current_index].operation_number
        last = card.steps[target - 1].operation_number
        span = f"Op {first}" if first == last else f"Op {first} through Op {last}"
        destination = ("mark the card Complete" if target >= len(card.steps)
                       else f"move the card to {_operation_label(card.steps[target])}")
        if messagebox.askyesno(
            "Finish Operations", f"Mark {span} finished and {destination}?\n"
            "Use this only when all of that work was actually completed.", parent=self,
        ):
            self._run(lambda: BoardStore.advance(card, through=target - 1))

    def relocate(self) -> None:
        card = self.selected
        if card is None or self.readonly.get():
            return
        station = simpledialog.askstring("Move Only", "Column name (no operations will be completed):\n"
                                        + ", ".join(self.stages), parent=self)
        if station is not None:
            self._run(lambda: BoardStore.relocate(card, station.strip()))

    def undo(self) -> None:
        if self.selected and not self.readonly.get() and messagebox.askyesno(
            "Reopen Operation", "Reopen the last finished operation and return the card to its work center?", parent=self,
        ):
            self._run(lambda: BoardStore.undo(self.selected))

    def add_station(self) -> None:
        if self.readonly.get():
            return
        name = simpledialog.askstring("Add Work Center", "Name for the additional work center:", parent=self)
        if name is not None:
            self._run(lambda: BoardStore.add_station(name))

    def machine_capacity(self) -> None:
        if self.readonly.get():
            return
        try:
            MachineCapacityDialog(self, self.stages, self.refresh_callback)
        except (RuntimeError, ValueError, OSError) as error:
            messagebox.showerror("Machine Capacity", str(error), parent=self)

    def job(self) -> None:
        if self.selected and not self.readonly.get():
            self.open_job(self.selected.row)

    def history(self) -> None:
        if self.selected is None:
            return
        try:
            rows = BoardStore.history(self.selected)
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Board History", str(error), parent=self)
            return
        self._text_window("Board History (latest 100 actions)", "\n".join(rows) or "No recorded board actions.")

    def _text_window(self, title, content) -> None:
        window = tk.Toplevel(self)
        window.title(title)
        window.geometry("900x500")
        text = tk.Text(window, wrap=tk.WORD)
        scroll = ttk.Scrollbar(window, command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        text.pack(fill=tk.BOTH, expand=True)
        text.insert("1.0", content)
        text.configure(state=tk.DISABLED)
        center_window(window)

    def _open_card_documents(self, card) -> None:
        self.selected = card
        self._selection_changed()
        self.documents()

    def documents(self) -> None:
        card = self.selected
        if card is None:
            return
        try:
            root = current_document_root()
            if root is None:
                raise ValueError("Set up Database > Document Folder before opening job documents.")
            po = PurchaseOrderStore.load(card.row.purchase_order_id)
            if po is None:
                raise ValueError("This PO no longer exists.")
            if card.row.is_component_job:
                job = JobStore.load(card.row.job_id)
                if job is None:
                    raise ValueError("This component job no longer exists.")
                source_line_id, build_id = job.entity_id, job.part_build_id
            else:
                line = next((line for line in po.line_items if line.entity_id == card.row.line_id), None)
                if line is None:
                    raise ValueError("This PO line no longer exists.")
                source_line_id, build_id = line.entity_id, line.part_build_id
            gathered = collect_documents(root, card.row.customer, [
                DocumentPart(card.row.part_number, card.row.revision, source_line_id, build_id),
            ], purchase_order_id=po.entity_id)
            priorities = {"Manufacturing Drawings": 0, "Inspection Drawings": 0, "Travelers": 1, "PO Attachments": 2}
            paths = sorted(gathered.paths, key=lambda path: (
                priorities.get(gathered.categories.get(path.resolve(), ""), 3), path.name.casefold(),
            ))
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Board Documents", str(error), parent=self)
            return
        window = tk.Toplevel(self)
        window.title(f"Documents - {card.row.part_number} / {card.row.display_number}")
        window.geometry("900x500")
        warnings = list(gathered.warnings)
        if not any(gathered.categories.get(path.resolve()) in ("Manufacturing Drawings", "Inspection Drawings") for path in paths):
            warnings.insert(0, "No drawing PDF found for this part/revision.")
        if not any(gathered.categories.get(path.resolve()) == "Travelers" for path in paths):
            warnings.insert(0, "No saved traveler PDF found.")
        ttk.Label(window, text="\n".join(warnings) or "Existing documents only. Double-click to open; no files are generated.",
                  wraplength=850).pack(fill=tk.X, padx=12, pady=8)
        table = ttk.Treeview(window, columns=("category", "file"), show="headings")
        table.heading("category", text="Category")
        table.heading("file", text="File")
        table.column("category", width=160)
        table.column("file", width=680)
        scroll = ttk.Scrollbar(window, command=table.yview)
        table.configure(yscrollcommand=scroll.set)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        table.pack(fill=tk.BOTH, expand=True)
        for index, path in enumerate(paths):
            table.insert("", tk.END, iid=str(index), values=(gathered.categories.get(path.resolve(), ""), path.name))

        def open_selected(_event=None):
            if table.selection():
                try:
                    open_file(paths[int(table.selection()[0])])
                except (OSError, RuntimeError) as error:
                    messagebox.showerror("Open Document", str(error), parent=window)

        table.bind("<Double-1>", open_selected)
        ttk.Button(window, text="Open Selected", command=open_selected).pack(pady=8)
        center_window(window)

    def open_display(self) -> None:
        if self._display is not None and self._display.winfo_exists():
            self._display.lift()
            return
        self._display = tk.Toplevel(self)
        self._display.title("Open ERP - Read-only Shop Board")
        self._display.geometry("1280x800")
        controls = ttk.Frame(self._display, padding=8)
        controls.pack(fill=tk.X)
        ttk.Button(controls, text="Refresh", command=self.refresh_callback).pack(side=tk.LEFT)
        ttk.Button(controls, text="Full Screen (Esc to exit)",
                   command=lambda: self._display.attributes("-fullscreen", True)).pack(side=tk.LEFT, padx=8)
        ttk.Label(controls, text="Read-only display | same filters as Board | no prices | refresh manually").pack(side=tk.LEFT)
        self._display.bind("<Escape>", lambda _e: self._display.attributes("-fullscreen", False))
        self._display_station = tk.StringVar(self._display, value="All")
        ttk.Label(controls, text="Work center").pack(side=tk.LEFT, padx=(12, 4))
        self._display_station_combo = ttk.Combobox(
            controls, textvariable=self._display_station, state="readonly", width=15, values=("All", *self.stages),
        )
        self._display_station_combo.pack(side=tk.LEFT)
        self._display_station.trace_add("write", lambda *_args: self._render_display())
        area = ttk.Frame(self._display)
        area.pack(fill=tk.BOTH, expand=True)
        area.columnconfigure(0, weight=1)
        area.rowconfigure(0, weight=1)
        self._display_canvas = tk.Canvas(area, highlightthickness=0)
        scroll = ttk.Scrollbar(area, orient=tk.HORIZONTAL, command=self._display_canvas.xview)
        vertical = ttk.Scrollbar(area, orient=tk.VERTICAL, command=self._display_canvas.yview)
        self._display_canvas.configure(xscrollcommand=scroll.set, yscrollcommand=vertical.set)
        scroll.grid(row=1, column=0, sticky="ew")
        vertical.grid(row=0, column=1, sticky="ns")
        self._display_canvas.grid(row=0, column=0, sticky="nsew")
        self._display_body = ttk.Frame(self._display_canvas, padding=8)
        self._display_canvas.create_window(0, 0, anchor=tk.NW, window=self._display_body)
        self._display_body.bind("<Configure>", lambda _e: self._display_canvas.configure(
            scrollregion=self._display_canvas.bbox("all")))
        self._render_display()

    def _render_display(self) -> None:
        self._display_canvas.configure(background=palette()["bg"])
        for child in self._display_body.winfo_children():
            child.destroy()
        loads = station_loads(self.cards, self.stages)
        self._display_station_combo.configure(values=("All", *self.stages))
        stages = self.stages if self._display_station.get() == "All" else (self._display_station.get(),)
        for index, stage in enumerate(stages):
            cards = [card for card in self.cards if card.location == stage
                     and (stage != "Delivered" or self.show_delivered.get())]
            box = ttk.Frame(self._display_body, padding=8)
            box.grid(row=0, column=index, sticky=tk.NW)
            _station_badge(box, f"{stage} ({len(cards)})", stage, large=True).pack(fill=tk.X)
            load = loads[stage]
            ttk.Label(box, text=f"Here {load.here_minutes / 60:.1f} h | Upcoming {load.upcoming_minutes / 60:.1f} h\n"
                      f"Unknown ops: {load.here_unknown + load.upcoming_unknown}", font=("", 12)).pack(anchor=tk.W)
            if stage not in ("New", "Complete", "Delivered"):
                ttk.Label(box, text=capacity_text(self.machines, stage, date.today()),
                          font=("", 12)).pack(anchor=tk.W)
                self._capacity_bar(box, stage, load, large=True)
                self._machine_bars(box, stage, large=True)
            for card in cards:
                container = ttk.Frame(box, relief=tk.SOLID, borderwidth=1)
                container.pack(fill=tk.X, pady=6)
                self._card_header(container, card, large=True).pack(fill=tk.X)
                ttk.Label(container, text=self._card_text(card), font=("", 13), wraplength=260,
                          foreground=self._card_color(card),
                          padding=10).pack(fill=tk.X)
