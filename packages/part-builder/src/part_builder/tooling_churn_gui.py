"""Part-specific copies of operation-type wear estimates."""

from __future__ import annotations

import copy
import tkinter as tk
from tkinter import messagebox, ttk
from qms_common.search_field import searchable_combobox

from tooling_library.churn import ChurnProfile
from tooling_library.churn_gui import ChurnEditor
from tooling_library.gui import _ERRORS, _dialog, _run
from tooling_library.persistence import ToolingStore

from .part_model import PartBuild


class ToolingChurnDialog:
    def __init__(self, parent: tk.Misc, build: PartBuild, store=ToolingStore) -> None:
        self.result: list[ChurnProfile] | None = None
        self.build = build
        self.store = store
        self.profiles = self.store.profiles()
        self.editors: list[ChurnEditor] = []
        self.window = _dialog(parent, "Part Tooling Churn")
        self.window.geometry("1200x700")
        body = ttk.Frame(self.window, padding=12)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(body, text="Percentages use Part Builder's summed minutes for each operation type, across all setups.",
                  style="Hint.TLabel").pack(anchor=tk.W)
        ttk.Label(body, text="Wear costs are separate Other Charges with no extra markup. "
                  "Do not also include the same wear allowance in a manual expense or shop rate.",
                  wraplength=1100, style="Hint.TLabel").pack(anchor=tk.W, pady=(2, 8))
        toolbar = ttk.Frame(body)
        toolbar.pack(fill=tk.X, pady=(0, 8))
        types = sorted({"Mill", "Turn", *(line.op_type.strip() for line in build.operation_lines
                                        if line.op_type.strip()), *(profile.op_type for profile in self.profiles)})
        self.op_type = tk.StringVar(self.window, value="Mill")
        ttk.Label(toolbar, text="Operation type").pack(side=tk.LEFT)
        ttk.Combobox(toolbar, textvariable=self.op_type, values=types, width=24, state="readonly").pack(
            side=tk.LEFT, padx=8,
        )
        ttk.Button(toolbar, text="Add Breakdown", command=self.add_group).pack(side=tk.LEFT)
        ttk.Button(toolbar, text="Remove Current Breakdown", command=self.remove_group).pack(side=tk.LEFT, padx=8)
        profile_bar = ttk.Frame(body)
        profile_bar.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(profile_bar, text="Reusable profile").pack(side=tk.LEFT)
        self.profile_choice = tk.StringVar(self.window)
        self.profile_combo = ttk.Combobox(profile_bar, textvariable=self.profile_choice, state="readonly", width=42,
                                          postcommand=self.refresh_profiles)
        self.profile_combo.pack(side=tk.LEFT, padx=8)
        searchable_combobox(self.profile_combo, self.profile_choice)
        ttk.Button(profile_bar, text="Apply Profile Copy", command=self.apply_profile).pack(side=tk.LEFT)
        ttk.Label(profile_bar, text="Create reusable profiles in Tooling Library > Tooling Churn.",
                  style="Hint.TLabel").pack(side=tk.LEFT, padx=12)
        self.notebook = ttk.Notebook(body)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        self.notebook.bind("<<NotebookTabChanged>>", lambda _event: self.render_profile_choices())
        buttons = ttk.Frame(body)
        buttons.pack(fill=tk.X, pady=(8, 0))
        ttk.Button(buttons, text="Apply to Part", command=self.accept).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="Cancel", command=self.window.destroy).pack(side=tk.RIGHT, padx=8)
        self.window.bind("<Escape>", lambda _event: self.window.destroy())
        for profile in build.tooling_churn:
            self.add_editor(profile)
        if not self.editors:
            self.add_group()
        self.render_profile_choices()

    def current_editor(self) -> ChurnEditor | None:
        selected = self.notebook.select()
        return next((editor for editor in self.editors if str(editor) == selected), None)

    def add_editor(self, profile: ChurnProfile) -> ChurnEditor:
        editor = ChurnEditor(
            self.notebook, profile, operation_minutes=self.build.minutes_for_type(profile.op_type), store=self.store,
        )
        self.editors.append(editor)
        self.notebook.add(editor, text=profile.op_type)
        self.notebook.select(editor)
        return editor

    def add_group(self) -> None:
        op_type = self.op_type.get().strip()
        for editor in self.editors:
            if editor.profile.op_type.strip().casefold() == op_type.casefold():
                self.notebook.select(editor)
                return
        self.add_editor(ChurnProfile(op_type=op_type))
        self.render_profile_choices()

    def remove_group(self) -> None:
        editor = self.current_editor()
        if editor is not None and messagebox.askyesno(
            "Remove Breakdown", f"Remove this part's {editor.profile.op_type} tooling breakdown?", parent=self.window,
        ):
            self.editors.remove(editor)
            self.notebook.forget(editor)
            editor.destroy()
            self.render_profile_choices()

    def matching_profiles(self) -> list[ChurnProfile]:
        editor = self.current_editor()
        return [profile for profile in self.profiles if editor is not None
                and profile.op_type.strip().casefold() == editor.profile.op_type.strip().casefold()]

    def render_profile_choices(self) -> None:
        if not hasattr(self, "profile_combo"):
            return
        self.profile_combo.configure(values=[f"{profile.name} [{profile.entity_id[:8]}]"
                                             for profile in self.matching_profiles()])
        self.profile_choice.set("")

    def refresh_profiles(self) -> None:
        try:
            self.profiles = self.store.profiles()
        except _ERRORS as error:
            messagebox.showerror("Tooling Churn", str(error), parent=self.window)
            return
        self.render_profile_choices()

    def apply_profile(self) -> None:
        editor = self.current_editor()
        index = self.profile_combo.current()
        choices = self.matching_profiles()
        if editor is None or index < 0 or index >= len(choices):
            messagebox.showinfo("Apply Profile", "Choose a profile for the current operation type.", parent=self.window)
            return
        if editor.profile.lines and not messagebox.askyesno(
            "Apply Profile", "Replace this breakdown with a copy of the selected profile?", parent=self.window,
        ):
            return
        profile = copy.deepcopy(choices[index])
        profile.op_type = editor.profile.op_type
        editor.display(profile)

    def collect(self) -> list[ChurnProfile]:
        profiles = [editor.collect() for editor in self.editors]
        candidate = copy.deepcopy(self.build)
        candidate.tooling_churn = profiles
        candidate.validate_tooling_churn()
        return profiles

    def accept(self) -> None:
        try:
            self.result = self.collect()
        except ValueError as error:
            messagebox.showerror("Tooling Churn", str(error), parent=self.window)
            return
        self.window.destroy()

    def show(self, parent: tk.Misc) -> list[ChurnProfile] | None:
        _run(self.window, parent)
        return self.result
