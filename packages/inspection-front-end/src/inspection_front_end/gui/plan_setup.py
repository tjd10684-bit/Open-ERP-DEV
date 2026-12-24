# gui/plan_setup.py

import os
import tkinter as tk
from tkinter import ttk
from tkinter import filedialog
from tkinter import messagebox

from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from customer_registry.picker import customer_combobox
from part_builder.gui import choose_part_build
from part_builder.folders import ensure_part_build_folder
from qms_common.database import DatabaseError
from qms_common.file_field import FileField, register_file_drop, single_file_from_drop
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton
from qms_common.session import jsonable, read_variables, write_variables

from qms_common.document_store import (
    DRAWINGS_FOLDER, INSPECTION_PLAN_FOLDER, DocumentStoreError, current_document_root, ensure_folder, list_documents,
)

from ..document_folders import (
    ballooned_copy_target,
    drawings_folder,
    file_inspection_pdf,
    inspection_plan_folder,
    is_clean_drawing,
    make_ballooned_copy,
)

from ..modules.drawing_callouts import parse_callout
from ..modules.general_inspection import get_inspection_filename
from ..stores import active

from ..modules.excel_storage import (
    ATTRIBUTE_MEASUREMENT_TYPES,
    Characteristic,
    InspectionPlan,
    TWO_GAUGE_MEASUREMENT_TYPE,
    VALID_MEASUREMENT_TYPES,
    load_plan_workbook,
    save_plan_workbook,
)
from ..modules.pdf_scanner import PdfScanError, scan_pdf
from ..modules.lookup_lists import UNIT_OPTIONS, load_inspection_method_options
from ..modules.characteristic_images import (
    IMAGE_EXTENSIONS, custom_image_folder, image_label, prepare_plan_images, upload_image,
)
from .characteristic_image import ImagePicker
from .drawing_view import DrawingError, LocationPicker, balloon_location

DISPLAY_COLUMNS = (
    "number", "nominal", "plus_tol", "minus_tol", "type", "description", "units", "inspection_method", "image_label",
)
# Shown before Image only while the plan has a two-gauge balloon, so the usual table still fits.
TWO_GAUGE_DISPLAY_COLUMNS = ("indicator_method", "indicator_reversed")


class PlanSetupFrame(ttk.Frame):

    def __init__(self, parent):

        super().__init__(parent)

        self.part_number_var = tk.StringVar()
        self.revision_var = tk.StringVar()
        self.customer_var = tk.StringVar()
        self.pdf_var = tk.StringVar()

        self.current_folder = None
        self.current_plan_file = None
        self.plan_change_handler = None
        self.pending_dimensions = []
        self.pdf_source_path = None
        self.balloon_locations = {}

        self.build_ui()
        register_file_drop(self, self.handle_dropped_files, include_children=True)
        self._session_saved = self._session_snapshot()

    # ==================================================
    # UI
    # ==================================================

    def build_ui(self):

        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)

        # ==================================================
        # Header Frame
        # ==================================================

        part_frame = ttk.LabelFrame(
            self,
            text="Inspection Plan Setup"
        )

        part_frame.grid(
            row=0,
            column=0,
            sticky="ew",
            padx=10,
            pady=10
        )

        part_frame.columnconfigure(1, weight=1)

        # ----------------------------
        # Part Number
        # ----------------------------

        ttk.Label(
            part_frame,
            text="Part Number:"
        ).grid(
            row=0,
            column=0,
            sticky="w",
            padx=5,
            pady=5
        )

        ttk.Entry(
            part_frame,
            textvariable=self.part_number_var
        ).grid(
            row=0,
            column=1,
            sticky="ew",
            padx=5,
            pady=5
        )

        ttk.Button(part_frame, text="Select Part...", command=self.select_part).grid(
            row=0, column=2, padx=5, pady=5
        )

        # ----------------------------
        # Revision
        # ----------------------------

        ttk.Label(
            part_frame,
            text="Revision:"
        ).grid(
            row=1,
            column=0,
            sticky="w",
            padx=5,
            pady=5
        )

        ttk.Entry(
            part_frame,
            textvariable=self.revision_var,
            width=15
        ).grid(
            row=1,
            column=1,
            sticky="w",
            padx=5,
            pady=5
        )

        # ----------------------------
        # Customer
        # ----------------------------

        ttk.Label(
            part_frame,
            text="Customer:"
        ).grid(
            row=2,
            column=0,
            sticky="w",
            padx=5,
            pady=5
        )

        customer_combobox(
            part_frame,
            self.customer_var,
            store=active().customers,
        ).grid(
            row=2,
            column=1,
            sticky="ew",
            padx=5,
            pady=5
        )

        # ----------------------------
        # Inspection PDF
        # ----------------------------

        ttk.Label(
            part_frame,
            text="Inspection PDF:"
        ).grid(
            row=3,
            column=0,
            sticky="w",
            padx=5,
            pady=5
        )

        self.pdf_field = FileField(
            part_frame,
            variable=self.pdf_var,
            title="Select Inspection PDF",
            filetypes=[("PDF Files", "*.pdf")],
            kind="PDF",
            on_change=self._pdf_selected,
            initialdir=self._drawings_directory,
        )
        self.pdf_field.grid(
            row=3,
            column=1,
            columnspan=2,
            sticky="ew",
            padx=5,
            pady=5
        )

        # ==================================================
        # Balloon Table
        # ==================================================

        balloon_frame = ttk.LabelFrame(
            self,
            text="Balloon Definitions"
        )

        balloon_frame.grid(
            row=2,
            column=0,
            sticky="nsew",
            padx=10,
            pady=5
        )

        balloon_frame.columnconfigure(0, weight=1)
        balloon_frame.rowconfigure(0, weight=1)

        columns = (
            "number",
            "nominal",
            "plus_tol",
            "minus_tol",
            "type",
            "description",
            "units",
            "inspection_method",
            "asset_tag",
            "asset_id",
            "image",
            "image_label",
            "indicator_method",
            "indicator_reversed",
            "indicator_asset_tag",
            "indicator_asset_id",
            "drawing_callout",
            "manual_limits",
        )

        self.tree = ttk.Treeview(
            balloon_frame,
            columns=columns,
            show="headings",
            displaycolumns=DISPLAY_COLUMNS,
        )

        self.tree.heading("number", text="#")
        self.tree.heading("nominal", text="Nominal")
        self.tree.heading("plus_tol", text="+ Tol")
        self.tree.heading("minus_tol", text="- Tol")
        self.tree.heading("type", text="Type")
        self.tree.heading("description", text="Description")
        self.tree.heading("units", text="Units")
        self.tree.heading("inspection_method", text="Inspection Method")
        self.tree.heading("asset_tag", text="Asset Tag")
        self.tree.heading("asset_id", text="Asset ID")
        self.tree.heading("image_label", text="Image")
        self.tree.heading("indicator_method", text="Indicator Method")
        self.tree.heading("indicator_reversed", text="Reverse Ind.")

        self.tree.column("number", width=45, anchor="center")
        self.tree.column("nominal", width=80, anchor="center")
        self.tree.column("plus_tol", width=75, anchor="center")
        self.tree.column("minus_tol", width=75, anchor="center")
        self.tree.column("type", width=80, anchor="center")
        self.tree.column("description", width=240)
        self.tree.column("units", width=60, anchor="center")
        self.tree.column("inspection_method", width=150)
        self.tree.column("image_label", width=140)
        self.tree.column("indicator_method", width=130)
        self.tree.column("indicator_reversed", width=85, anchor="center")
        # "asset_tag" is intentionally excluded from displaycolumns above,
        # so it is stored on each row but hidden from the visible table.

        self.tree.grid(
            row=0,
            column=0,
            sticky="nsew"
        )

        scrollbar = ttk.Scrollbar(
            balloon_frame,
            orient="vertical",
            command=self.tree.yview
        )

        scrollbar.grid(
            row=0,
            column=1,
            sticky="ns"
        )

        self.tree.configure(
            yscrollcommand=scrollbar.set
        )
        horizontal = ttk.Scrollbar(balloon_frame, orient="horizontal", command=self.tree.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.tree.configure(xscrollcommand=horizontal.set)

        self.tree.bind(
            "<Double-1>",
        self.edit_cell
        )

        # ==================================================
        # Balloon controls
        # ==================================================

        balloon_controls = ttk.Frame(self)
        balloon_controls.grid(
            row=1,
            column=0,
            sticky="ew",
            padx=10,
            pady=(7, 0)
        )
        self.drawing_button = ttk.Menubutton(balloon_controls, text="Drawing...")
        self.drawing_menu = tk.Menu(self.drawing_button, tearoff=False)
        self.drawing_menu.add_command(label="Scan PDF for Dimensions", command=self.scan_pdf_dimensions)
        self.drawing_menu.add_command(label="Review Extracted Balloons", command=self.review_extracted_balloons)
        self.drawing_menu.add_command(label="Set Location...", command=self.set_balloon_location)
        self.drawing_button.configure(menu=self.drawing_menu)

        self.balloons_button = ttk.Menubutton(balloon_controls, text="Balloons...")
        self.balloons_menu = tk.Menu(self.balloons_button, tearoff=False)
        self.balloons_menu.add_command(label="Refresh Balloons", command=self.refresh_balloon_table)
        self.balloons_menu.add_command(label="Add Balloon", command=self.add_balloon_row)
        self.balloons_menu.add_command(label="Remove Balloon", command=self.remove_balloon_row)
        self.balloons_button.configure(menu=self.balloons_menu)

        self.image_button = ttk.Menubutton(balloon_controls, text="Image...")
        self.image_menu = tk.Menu(self.image_button, tearoff=False)
        self.image_menu.add_command(label="Set Image...", command=self.set_characteristic_image)
        self.image_menu.add_command(label="Clear Image", command=self.clear_characteristic_image)
        self.image_button.configure(menu=self.image_menu)
        for button in (self.drawing_button, self.balloons_button, self.image_button):
            button.pack(side="left", padx=5)

        # ==================================================
        # Plan controls
        # ==================================================

        button_frame = ttk.Frame(self)

        button_frame.grid(
            row=3,
            column=0,
            sticky="ew",
            padx=10,
            pady=(7, 10)
        )

        ttk.Button(
            button_frame,
            text="New Plan",
            command=self.new_plan
        ).pack(
            side="left",
            padx=5
        )

        ttk.Button(
            button_frame,
            text="Load Plan",
            command=self.load_plan
        ).pack(
            side="left",
            padx=5
        )

        SaveButton(
            button_frame,
            text="Save Plan",
            command=self.save_plan
        ).pack(
            side="left",
            padx=5
        )

    def get_current_plan(self):
        """Return the plan currently displayed in the editor."""
        return InspectionPlan(
            part_number=self.part_number_var.get().strip(),
            revision=self.revision_var.get().strip(),
            customer=self.customer_var.get().strip(),
            inspection_pdf=self.pdf_var.get().strip(),
            characteristics=[
                Characteristic(
                    balloon=balloon["number"],
                    description=balloon["description"],
                    measurement_type=balloon["type"],
                    nominal=balloon["nominal"],
                    plus_tolerance=balloon["plus_tol"],
                    minus_tolerance=balloon["minus_tol"],
                    units=balloon["units"],
                    inspection_method=balloon["inspection_method"],
                    pdf_page=balloon.get("pdf_page", 0),
                    pdf_x=balloon.get("pdf_x", 0.0),
                    pdf_y=balloon.get("pdf_y", 0.0),
                    pdf_width=balloon.get("pdf_width", 0.0),
                    pdf_height=balloon.get("pdf_height", 0.0),
                    asset_tag=balloon.get("asset_tag", ""),
                    asset_id=balloon.get("asset_id", ""),
                    image=balloon.get("image", ""),
                    indicator_method=balloon.get("indicator_method", ""),
                    indicator_asset_tag=balloon.get("indicator_asset_tag", ""),
                    indicator_asset_id=balloon.get("indicator_asset_id", ""),
                    indicator_reversed=balloon.get("indicator_reversed", False),
                    drawing_callout=balloon.get("drawing_callout", ""),
                    manual_limits=balloon.get("manual_limits", False),
                )
                for balloon in self.get_balloons_from_tree()
            ],
        )

    def _session_variables(self):
        return {
            "part_number": self.part_number_var,
            "revision": self.revision_var,
            "customer": self.customer_var,
            "inspection_pdf": self.pdf_var,
        }

    def _session_tree_rows(self):
        rows = []
        for item in self.tree.get_children():
            rows.append({
                "values": list(self.tree.item(item, "values")),
                "location": dict(self.balloon_locations.get(item, {})),
            })
        return rows

    def _session_snapshot(self):
        return (
            read_variables(self._session_variables()),
            self._session_tree_rows(),
            str(self.current_folder) if self.current_folder else "",
            str(self.current_plan_file) if self.current_plan_file else "",
            str(self.pdf_source_path) if self.pdf_source_path else "",
        )

    # Session timeout (qms_common.session.SessionParticipant)
    session_key = "inspection_front_end.plan"

    def has_unsaved_changes(self) -> bool:
        return self._session_snapshot() != self._session_saved

    def session_title(self) -> str:
        part = self.part_number_var.get().strip() or "new plan"
        revision = self.revision_var.get().strip()
        return f"Inspection plan - {part}" + (f" rev {revision}" if revision else "")

    def session_save(self) -> None:
        if self.current_folder:
            self.save_plan()

    def session_draft(self) -> dict:
        try:
            plan = jsonable(self.get_current_plan())
        except Exception:  # noqa: BLE001 - raw tree rows still keep invalid edits.
            plan = None
        return {
            "plan": plan,
            "fields": read_variables(self._session_variables()),
            "tree": self._session_tree_rows(),
            "current_folder": str(self.current_folder) if self.current_folder else None,
            "current_plan_file": str(self.current_plan_file) if self.current_plan_file else None,
            "pdf_source_path": str(self.pdf_source_path) if self.pdf_source_path else None,
        }

    def session_restore(self, draft: dict) -> None:
        self.current_folder = draft.get("current_folder")
        self.current_plan_file = draft.get("current_plan_file")
        pdf_source = draft.get("pdf_source_path")
        self.pdf_source_path = Path(pdf_source) if pdf_source else None
        write_variables(self._session_variables(), draft.get("fields", {}))
        self.close_cell_editor(save=False)
        self.tree.delete(*self.tree.get_children())
        self.balloon_locations = {}
        for row in draft.get("tree", []):
            item = self.tree.insert("", "end", values=tuple(row.get("values", ())))
            self.balloon_locations[item] = dict(row.get("location", {}))
            self.tree.set(item, "image_label", image_label(self.tree.set(item, "image")))
        self._update_indicator_columns()
        self._session_saved = None

    # ==================================================
    # PDF
    # ==================================================

    def _drawings_directory(self):
        try:
            return drawings_folder(
                self.customer_var.get(), self.part_number_var.get(), self.revision_var.get()
            )
        except (DatabaseError, DocumentStoreError, OSError) as error:
            messagebox.showerror("Customer Drawings", str(error), parent=self.winfo_toplevel())
            return None

    def prepare_inspection_pdf(self, folder):
        """File an attachment before saving, without editing a clean customer drawing."""
        value = self.pdf_var.get().strip()
        if not value:
            self.pdf_source_path = None
            return ""
        source = Path(value)
        if not source.is_absolute():
            if not self.current_folder:
                raise DocumentStoreError("Load a plan before using a relative Inspection PDF.")
            source = Path(self.current_folder) / source
        self.pdf_source_path = file_inspection_pdf(
            source, Path(folder), self.part_number_var.get(), self.revision_var.get()
        )
        self.pdf_var.set(str(self.pdf_source_path))
        return str(self.pdf_source_path)

    def _pdf_selected(self, path):
        selected = Path(path)
        if is_clean_drawing(selected):
            ballooned = self._ballooned_copy(selected)
            if ballooned is None:
                self.pdf_var.set(str(self.pdf_source_path) if self.pdf_source_path else "")
                return
            selected = ballooned
        self.pdf_source_path = selected
        self.pdf_var.set(str(self.pdf_source_path))

    def _ballooned_copy(self, drawing):
        """Balloons go on a copy in the revision folder so the customer drawing stays clean."""
        target = ballooned_copy_target(drawing, self.part_number_var.get(), self.revision_var.get())
        parent = self.winfo_toplevel()
        if target.exists():
            choice = messagebox.askyesnocancel(
                "Inspection PDF",
                f"A ballooned copy already exists:\n{target}\n\n"
                "Yes - use the existing ballooned copy\n"
                "No - make a fresh copy of the clean drawing\n"
                "Cancel - keep the current Inspection PDF",
                parent=parent,
            )
            if choice is None:
                return None
            if choice:
                return target
        try:
            copy = make_ballooned_copy(drawing, target)
        except (DocumentStoreError, OSError) as error:
            messagebox.showerror("Inspection PDF", str(error), parent=parent)
            return None
        messagebox.showinfo(
            "Inspection PDF",
            "The customer drawing stays clean in DRAWINGS. Balloon this working copy:\n"
            f"{copy}",
            parent=parent,
        )
        return copy

    def handle_dropped_files(self, paths):
        """Drop a PDF, a reusable plan, or a custom image for the selected characteristic."""
        selected, problem = single_file_from_drop(
            paths, {".pdf", ".xlsx"} | IMAGE_EXTENSIONS, kind="PDF, inspection plan or image",
        )
        if selected is None:
            messagebox.showwarning("Inspection Plan", problem, parent=self.winfo_toplevel())
        elif selected.suffix.lower() == ".pdf":
            self.pdf_field.set_path(selected)
        elif selected.suffix.lower() == ".xlsx":
            self.load_plan(selected)
        else:
            items = self.tree.selection()
            if len(items) != 1:
                messagebox.showwarning(
                    "Inspection Image", "Select one balloon before dropping an image.", parent=self.winfo_toplevel(),
                )
                return
            self.close_cell_editor()
            try:
                folder = self._custom_image_folder(self.winfo_toplevel())
                if folder is not None:
                    self._set_image(items[0], str(upload_image(selected, folder)))
            except (DatabaseError, DocumentStoreError, OSError, ValueError) as error:
                messagebox.showerror("Inspection Image", str(error), parent=self.winfo_toplevel())

    # ==================================================
    # New Plan
    # ==================================================

    def select_part(self):
        try:
            build_id = choose_part_build(self, store=active().part_builds)
        except (DatabaseError, DocumentStoreError, OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Select Part", str(error), parent=self.winfo_toplevel())
            return False
        if not build_id:
            return False
        return self.select_part_build(build_id)

    def select_part_build(self, build_id: str) -> bool:
        """Load the exact saved build through the same plan/drawing workflow as Select Part."""
        parent = self.winfo_toplevel()
        try:
            build = active().part_builds.load(build_id)
            if build is None:
                raise DocumentStoreError("The selected part build no longer exists in this database.")
            folder = ensure_part_build_folder(current_document_root(), build)
            filename = get_inspection_filename(build.revision)
            candidates = (folder / filename, folder / INSPECTION_PLAN_FOLDER / filename)
            plan_file = next((path for path in candidates if path.is_file()), None)
            plan = load_plan_workbook(plan_file) if plan_file else InspectionPlan(
                part_number=build.part_number, revision=build.revision, customer=build.customer,
            )
            if plan_file and (
                plan.part_number.strip().casefold(), plan.revision.strip().casefold(),
                plan.customer.strip().casefold(),
            ) != (
                build.part_number.strip().casefold(), build.revision.strip().casefold(),
                build.customer.strip().casefold(),
            ):
                raise DocumentStoreError(f"The inspection plan does not match the selected part:\n{plan_file}")
            drawings = [
                path for path in list_documents(folder / DRAWINGS_FOLDER)
                if path.suffix.lower() == ".pdf"
            ] if plan_file is None else []
        except (DatabaseError, DocumentStoreError, OSError, RuntimeError, ValueError, BadZipFile, ParseError) as error:
            messagebox.showerror("Select Part", str(error), parent=parent)
            return False

        if self.plan_change_handler:
            if not self.plan_change_handler():
                return False
        elif self.has_unsaved_changes() and not messagebox.askyesno(
            "Change Inspection Plan", "Discard the current plan changes and select this part?", parent=parent,
        ):
            return False

        self.display_plan(plan)
        self.pending_dimensions = []
        self.current_folder = str(plan_file.parent if plan_file else folder)
        self.current_plan_file = str(plan_file or folder / filename)
        if plan_file:
            self._session_saved = self._session_snapshot()
            messagebox.showinfo("Select Part", f"Loaded inspection plan:\n{plan_file}", parent=parent)
            if self.pdf_source_path and not self.pdf_source_path.is_file():
                messagebox.showwarning(
                    "Inspection PDF Missing",
                    f"The plan was loaded, but its linked PDF was not found:\n{self.pdf_source_path}\n\n"
                    "Use Browse to select the correct drawing before inspecting.",
                    parent=parent,
                )
            return True

        self._session_saved = None
        if not drawings:
            messagebox.showinfo(
                "Select Part", "Part details filled in. No PDF drawing is attached to this revision.\n\n"
                "Add the drawing in Part Builder or use Browse here, then define the inspection characteristics.",
                parent=parent,
            )
            return True
        if not messagebox.askyesno(
            "Use Attached Drawing", "No saved inspection plan was found.\n\n"
            "Use an attached customer drawing to create this plan? The clean drawing will stay unchanged.",
            parent=parent,
        ):
            return True
        if len(drawings) == 1:
            self._pdf_selected(drawings[0])
        else:
            selected = filedialog.askopenfilename(
                parent=parent, title="Choose Attached Customer Drawing",
                initialdir=str(folder / DRAWINGS_FOLDER), filetypes=[("PDF Files", "*.pdf")],
            )
            if selected:
                self._pdf_selected(selected)
        return True

    def new_plan(self):
        if self.plan_change_handler and not self.plan_change_handler():
            return

        # Clear header information

        self.part_number_var.set("")
        self.revision_var.set("")
        self.customer_var.set("")
        self.pdf_var.set("")

        # Clear loaded file references

        self.current_folder = None
        self.current_plan_file = None
        self.pending_dimensions = []
        self.pdf_source_path = None
        self.balloon_locations = {}

        # Clear balloon display

        self.tree.delete(
            *self.tree.get_children()
        )
        self._update_indicator_columns()

        messagebox.showinfo(
            "New Plan",
            "New Inspection Plan created.\n\n"
            "Use Save Plan or save a job to create the plan files."
        )
        self._session_saved = self._session_snapshot()

    # ==================================================
    # Add Balloon
    # ==================================================

    def scan_pdf_dimensions(self):
        pdf_name = self.pdf_var.get().strip()
        if not pdf_name:
            messagebox.showwarning(
                "Missing Inspection PDF",
                "Select an inspection PDF before scanning."
            )
            return

        pdf_path = Path(pdf_name)
        if not pdf_path.is_absolute():
            if not self.current_folder:
                messagebox.showwarning(
                    "No Inspection Folder",
                    "Save or load an inspection plan before scanning a relative PDF filename."
                )
                return
            pdf_path = Path(self.current_folder) / pdf_path

        try:
            self.pending_dimensions = scan_pdf(pdf_path)
        except PdfScanError as error:
            messagebox.showerror("PDF Scan Error", str(error))
            return

        if not self.pending_dimensions:
            messagebox.showinfo(
                "No Dimensions Found",
                "No simple dimensional callouts were found in the PDF."
            )
            return

        self.review_extracted_balloons()

    def review_extracted_balloons(self):
        if not self.pending_dimensions:
            messagebox.showinfo(
                "No Extracted Balloons",
                "Scan an inspection PDF before reviewing extracted balloons."
            )
            return

        try:
            self.open_inspection_pdf()
        except OSError as error:
            messagebox.showerror(
                "Open PDF Error",
                f"Could not open the inspection PDF in the default viewer:\n{error}"
            )
            return

        dialog = tk.Toplevel(self)
        dialog.title("Review Extracted Balloons")
        dialog.geometry("850x360")
        dialog.transient(self.winfo_toplevel())
        center_window(dialog, self)
        dialog.grab_set()

        columns = (
            "text",
            "nominal",
            "plus_tol",
            "minus_tol",
            "units",
            "description",
        )
        tree = ttk.Treeview(dialog, columns=columns, show="headings")
        headings = {
            "text": "Extracted Text",
            "nominal": "Nominal",
            "plus_tol": "+ Tol",
            "minus_tol": "- Tol",
            "units": "Units",
            "description": "Description",
        }
        for column in columns:
            tree.heading(column, text=headings[column])
        tree.column("text", width=180)
        tree.column("nominal", width=100, anchor="center")
        tree.column("plus_tol", width=100, anchor="center")
        tree.column("minus_tol", width=100, anchor="center")
        tree.column("units", width=80, anchor="center")
        tree.column("description", width=220)
        tree.pack(fill="both", expand=True, padx=10, pady=10)

        for proposed in self.pending_dimensions:
            tree.insert(
                "",
                "end",
                values=(
                    proposed.text,
                    proposed.nominal,
                    proposed.plus_tolerance,
                    proposed.minus_tolerance,
                    proposed.units,
                    proposed.description,
                )
            )

        button_frame = ttk.Frame(dialog)
        button_frame.pack(fill="x", padx=10, pady=(0, 10))

        def add_selected():
            selected = tree.selection()
            if not selected:
                messagebox.showwarning(
                    "No Balloons Selected",
                    "Select one or more extracted rows first.",
                    parent=dialog,
                )
                return
            selected_indexes = [tree.index(item) for item in selected]
            self.add_proposed_dimensions(
                self.pending_dimensions[index] for index in selected_indexes
            )
            dialog.destroy()

        def add_all():
            self.add_proposed_dimensions(self.pending_dimensions)
            dialog.destroy()

        ttk.Button(
            button_frame,
            text="Add Selected",
            command=add_selected
        ).pack(side="left", padx=5)
        ttk.Button(
            button_frame,
            text="Add All",
            command=add_all
        ).pack(side="left", padx=5)
        ttk.Button(
            button_frame,
            text="Cancel",
            command=dialog.destroy
        ).pack(side="right", padx=5)

    def add_proposed_dimensions(self, dimensions):
        next_number = len(self.tree.get_children()) + 1
        for offset, proposed in enumerate(dimensions):
            self.tree.insert(
                "",
                "end",
                values=(
                    next_number + offset,
                    proposed.nominal,
                    proposed.plus_tolerance,
                    proposed.minus_tolerance,
                    proposed.measurement_type,
                    proposed.description,
                    proposed.units,
                    proposed.inspection_method,
                    "",
                    "",
                    "",
                    "None",
                )
            )
            item = self.tree.get_children()[-1]
            self.balloon_locations[item] = {
                "pdf_page": proposed.page,
                "pdf_x": proposed.x,
                "pdf_y": proposed.y,
                "pdf_width": proposed.width,
                "pdf_height": proposed.height,
            }
        self.pending_dimensions = []

    def _inspection_pdf_file(self) -> Path:
        """The selected inspection PDF as an existing absolute path, or raise OSError."""
        pdf_name = self.pdf_var.get().strip()
        if not pdf_name:
            raise OSError("No inspection PDF has been selected.")

        pdf_path = Path(pdf_name)
        if not pdf_path.is_absolute():
            if not self.current_folder:
                raise OSError(
                    "The inspection PDF path is relative and no inspection "
                    "folder is loaded."
                )
            pdf_path = Path(self.current_folder) / pdf_path

        if not pdf_path.is_file():
            raise OSError(f"Inspection PDF does not exist:\n{pdf_path}")
        return pdf_path

    def open_inspection_pdf(self):
        """Open the selected inspection PDF with the OS default viewer."""
        pdf_path = self._inspection_pdf_file()

        if os.name == "nt":
            os.startfile(str(pdf_path))
        else:
            raise OSError(
                "Opening the default PDF viewer is only implemented for Windows."
            )

    def add_balloon_row(self):
        existing_numbers = [
            int(self.tree.set(item, "number"))
            for item in self.tree.get_children()
        ]
        next_number = max(existing_numbers, default=0) + 1

        self.tree.insert(
            "",
            "end",
            values=(
                next_number,      # balloon number
                0.0,              # nominal
                0.0,              # plus tol
                0.0,              # minus tol
                "direct",         # type
                "",               # description
                "",               # units
                "",               # inspection method
                "",               # asset tag (hidden)
                "",               # asset ID (hidden)
                "",               # image path (hidden)
                "None",
            )
        )

    def remove_balloon_row(self):
        selected = self.tree.selection()
        if not selected:
            messagebox.showwarning(
                "No Balloons Selected",
                "Select one or more balloons to remove.",
                parent=self.winfo_toplevel(),
            )
            return

        if not messagebox.askyesno(
            "Remove Balloon",
            f"Remove {len(selected)} selected balloon(s) from this plan?",
            parent=self.winfo_toplevel(),
        ):
            return

        for item in selected:
            self.tree.delete(item)
            self.balloon_locations.pop(item, None)
        self._update_indicator_columns()

    def set_balloon_location(self):
        """Draw (or clear) the selected balloon's location box on the inspection PDF."""
        selected = self.tree.selection()
        if len(selected) != 1:
            messagebox.showwarning(
                "Set Location",
                "Select one balloon to set its location on the drawing.",
                parent=self.winfo_toplevel(),
            )
            return
        item = selected[0]
        self.close_cell_editor()
        try:
            pdf_path = self._inspection_pdf_file()
            picker = LocationPicker(
                self.winfo_toplevel(), pdf_path, self.tree.set(item, "number"),
                balloon_location(self.balloon_locations.get(item, {})),
            )
        except (OSError, DrawingError) as error:
            messagebox.showerror("Set Location", str(error), parent=self.winfo_toplevel())
            return
        result = picker.run()
        if result is not None and self.tree.exists(item):
            self.balloon_locations[item] = result

    def _set_image(self, item, path):
        self.tree.set(item, "image", path)
        self.tree.set(item, "image_label", image_label(path))

    def set_characteristic_image(self, item=None):
        self.close_cell_editor()
        selected = (item,) if item else self.tree.selection()
        if len(selected) != 1:
            messagebox.showwarning(
                "Inspection Image", "Select one balloon to assign an image.", parent=self.winfo_toplevel(),
            )
            return
        item = selected[0]
        self.tree.selection_set(item)
        picker = ImagePicker(
            self.winfo_toplevel(), balloon=self.tree.set(item, "number"),
            description=self.tree.set(item, "description"), method=self.tree.set(item, "inspection_method"),
            current=self.tree.set(item, "image"), custom_folder=self._custom_image_folder,
        )
        result = picker.run()
        if result is not None and self.tree.exists(item):
            self._set_image(item, result)
        self.tree.focus_set()

    def clear_characteristic_image(self):
        self.close_cell_editor()
        selected = self.tree.selection()
        if len(selected) != 1:
            messagebox.showwarning(
                "Inspection Image", "Select one balloon to clear its image.", parent=self.winfo_toplevel(),
            )
            return
        self._set_image(selected[0], "")
        self.tree.focus_set()

    def _plan_folder(self, parent=None):
        if self.current_plan_file:
            return Path(self.current_plan_file).parent
        if self.current_folder:
            return Path(self.current_folder)
        folder = inspection_plan_folder(
            self.customer_var.get(), self.part_number_var.get(), self.revision_var.get(),
        )
        if folder is not None:
            return folder
        selected = filedialog.askdirectory(
            parent=parent or self.winfo_toplevel(), title="Select Inspection Folder",
        )
        return Path(selected) if selected else None

    def _custom_image_folder(self, parent):
        if not self.part_number_var.get().strip():
            raise ValueError("Select or enter a part number before using custom images.")
        folder = self._plan_folder(parent)
        if folder is None:
            return None
        images = custom_image_folder(folder)
        ensure_folder(folder, images.relative_to(folder).as_posix())
        self.current_folder = str(folder)
        return images

    # ==================================================
    # Save
    # ==================================================

    def persist_plan(self) -> Path:
        """Save the reusable plan, including unfinished plans, or raise on failure."""
        plan = self.get_current_plan()
        if not plan.part_number:
            raise ValueError("Enter a part number before saving the inspection plan.")
        folder = self._plan_folder()
        path = Path(self.current_plan_file) if self.current_plan_file else None
        if folder is None:
            raise ValueError("No inspection folder selected; the plan and job were not saved.")
        path = path or folder / get_inspection_filename(plan.revision)
        if path.is_file():
            previous = load_plan_workbook(path)
            plan.plan_created = previous.plan_created
            plan.plan_notes = previous.plan_notes
        plan.inspection_pdf = self.prepare_inspection_pdf(folder)
        plan = prepare_plan_images(plan, folder)
        save_plan_workbook(path, plan)
        for item, characteristic in zip(self.tree.get_children(), plan.characteristics):
            self._set_image(item, characteristic.image)
        self.current_folder = str(folder)
        self.current_plan_file = str(path)
        self._session_saved = self._session_snapshot()
        return path

    def save_plan(self):
        try:
            path = self.persist_plan()
        except (DatabaseError, DocumentStoreError, OSError, RuntimeError, ValueError, BadZipFile, ParseError) as error:
            messagebox.showerror("Save Plan Error", str(error), parent=self.winfo_toplevel())
            return
        messagebox.showinfo("Saved", f"Inspection Plan Saved\n\n{path}", parent=self.winfo_toplevel())

    # ==================================================
    # Collect Balloons From Treeview
    # ==================================================

    def get_balloons_from_tree(self):
        self.close_cell_editor()
        balloons = []

        for item in self.tree.get_children():

            values = self.tree.item(
                item,
                "values"
            )
            if values[4] not in VALID_MEASUREMENT_TYPES:
                raise ValueError(
                    "Every balloon must have a valid measurement type: "
                    "direct, indirect, gonogo, visual, or twogauge."
                )

            def limit(text, name):
                text = str(text).strip()
                if not text and values[4] in ATTRIBUTE_MEASUREMENT_TYPES:
                    return None
                try:
                    return float(text)
                except ValueError:
                    raise ValueError(f"Balloon {values[0]}: enter a number for {name}.") from None

            nominal = limit(values[1], "Nominal")
            plus_tolerance = limit(values[2], "Plus Tolerance")
            minus_tolerance = limit(values[3], "Minus Tolerance")
            callout = str(values[16]) if len(values) > 16 else ""
            manual = len(values) > 17 and values[17] == "Yes"
            if (plus_tolerance or 0) < 0 or (minus_tolerance or 0) < 0:
                if not callout or manual or plus_tolerance is None or minus_tolerance is None:
                    raise ValueError("Enter tolerances as positive amounts")
                fit = parse_callout(callout)
                if ((fit.plus < 0) != (plus_tolerance < 0) or (fit.minus < 0) != (minus_tolerance < 0)
                        or plus_tolerance + minus_tolerance < 0):
                    raise ValueError("Check the signed drawing limits in Qt Quality Builder.")

            balloons.append({

                "number": int(values[0]),

                "nominal": nominal,

                "plus_tol": plus_tolerance,

                "minus_tol": minus_tolerance,

                "type": values[4],

                "description": values[5],

                "units": values[6],

                "inspection_method": values[7],

                "asset_tag": values[8],
                "asset_id": values[9] if len(values) > 9 else "",
                "image": values[10] if len(values) > 10 else "",
                "indicator_method": values[12] if len(values) > 12 else "",
                "indicator_reversed": len(values) > 13 and values[13] == "Yes",
                "indicator_asset_tag": values[14] if len(values) > 14 else "",
                "indicator_asset_id": values[15] if len(values) > 15 else "",
                "drawing_callout": callout,
                "manual_limits": manual,

                **self.balloon_locations.get(item, {}),

            })

        return balloons

    # ==================================================
    # Load
    # ==================================================

    def load_plan(self, plan_file=None):

        if plan_file is None:
            plan_file = filedialog.askopenfilename(
                title="Select Inspection Plan",
                filetypes=[
                    ("Excel Inspection Plans", "*.xlsx")
                ]
            )

        if not plan_file:
            return
        plan_file = str(plan_file)

        try:
            plan_workbook = load_plan_workbook(plan_file)
            selected_path = Path(plan_file)
            same_plan = (
                self.current_plan_file is not None
                and Path(self.current_plan_file).resolve() == selected_path.resolve()
            )
            if (
                not same_plan
                and self.plan_change_handler
                and not self.plan_change_handler()
            ):
                return

            self.current_plan_file = plan_file
            self.current_folder = str(selected_path.parent)

            self.part_number_var.set(plan_workbook.part_number)
            self.revision_var.set(plan_workbook.revision)
            self.customer_var.set(plan_workbook.customer)
            self.pdf_source_path = Path(plan_workbook.inspection_pdf) if plan_workbook.inspection_pdf else None
            self.pdf_var.set(plan_workbook.inspection_pdf)

            self._show_characteristics(plan_workbook.characteristics)

            messagebox.showinfo(
                "Loaded",
                f"Loaded:\n{Path(plan_file).name}"
            )
            self._session_saved = self._session_snapshot()

        except Exception as e:

            messagebox.showerror(
                "Load Error",
                str(e)
            )

        
    # ==================================================
    # Balloons
    # ==================================================

    def display_plan(self, plan):
        """Display plan data loaded from a job workbook without changing its path."""
        self.part_number_var.set(plan.part_number)
        self.revision_var.set(plan.revision)
        self.customer_var.set(plan.customer)
        self.pdf_source_path = Path(plan.inspection_pdf) if plan.inspection_pdf else None
        self.pdf_var.set(plan.inspection_pdf)
        self.current_folder = None
        self.current_plan_file = None
        self._show_characteristics(plan.characteristics)
        self._session_saved = self._session_snapshot()

    def refresh_balloon_table(self):
        """Reload the characteristics from the selected plan file; never creates a file."""
        if not self.current_plan_file:
            return
        try:
            plan = load_plan_workbook(self.current_plan_file)
        except Exception as e:
            messagebox.showerror("Balloon Error", str(e))
            return
        self._show_characteristics(plan.characteristics)

    def _show_characteristics(self, characteristics):
        self.close_cell_editor(save=False)
        self.tree.delete(*self.tree.get_children())
        self.balloon_locations = {}
        for characteristic in sorted(characteristics, key=lambda item: item.balloon):
            item = self.tree.insert(
                "",
                "end",
                values=(
                    characteristic.balloon,
                    "" if characteristic.nominal is None else characteristic.nominal,
                    "" if characteristic.plus_tolerance is None else characteristic.plus_tolerance,
                    "" if characteristic.minus_tolerance is None else characteristic.minus_tolerance,
                    characteristic.measurement_type,
                    characteristic.description,
                    characteristic.units,
                    characteristic.inspection_method,
                    characteristic.asset_tag,
                    characteristic.asset_id,
                    characteristic.image,
                    image_label(characteristic.image),
                    characteristic.indicator_method,
                    "Yes" if characteristic.indicator_reversed else "",
                    characteristic.indicator_asset_tag,
                    characteristic.indicator_asset_id,
                    characteristic.drawing_callout,
                    "Yes" if characteristic.manual_limits else "",
                ),
            )
            self.balloon_locations[item] = {
                "pdf_page": characteristic.pdf_page,
                "pdf_x": characteristic.pdf_x,
                "pdf_y": characteristic.pdf_y,
                "pdf_width": characteristic.pdf_width,
                "pdf_height": characteristic.pdf_height,
            }
        self._update_indicator_columns()

    def _update_indicator_columns(self):
        two_gauge = any(
            self.tree.set(item, "type") == TWO_GAUGE_MEASUREMENT_TYPE for item in self.tree.get_children()
        )
        display = list(DISPLAY_COLUMNS)
        if two_gauge:
            display[-1:-1] = TWO_GAUGE_DISPLAY_COLUMNS
        self.tree.configure(displaycolumns=display)

    def edit_cell(self, event):
        selected = self.tree.identify_row(event.y)
        column = self.tree.identify_column(event.x)
        if not selected or not column:
            return
        display = self.tree["displaycolumns"]
        if display in ("#all", ("#all",)):
            display = self.tree["columns"]
        self.open_cell_editor(selected, display[int(column.replace("#", "")) - 1])

    def open_cell_editor(self, selected, column_name):
        """Edit one balloon cell in place. Lists open straight away and save on selection."""
        self.close_cell_editor()
        if column_name == "image_label":
            self.set_characteristic_image(selected)
            return
        if column_name in ("nominal", "plus_tol", "minus_tol", "units") and self.tree.set(selected, "drawing_callout"):
            messagebox.showwarning("Drawing Callout", "Edit this drawing callout in Qt Quality Builder.", parent=self)
            return
        self.tree.see(selected)
        self.tree.update_idletasks()
        bbox = self.tree.bbox(selected, column_name)
        if not bbox:
            return
        x, y, width, height = bbox
        current_value = self.tree.set(selected, column_name)

        choices = {
            "type": VALID_MEASUREMENT_TYPES, "units": UNIT_OPTIONS, "indicator_reversed": ("No", "Yes"),
        }.get(column_name)
        if choices is not None:
            editor = ttk.Combobox(self.tree, values=choices, state="readonly")
            editor.set(current_value if current_value in choices else "")
        elif column_name in ("inspection_method", "indicator_method"):
            try:
                methods = load_inspection_method_options()
            except (RuntimeError, OSError) as error:
                messagebox.showerror("Inspection Methods", str(error), parent=self)
                return
            editor = ttk.Combobox(self.tree, values=methods)

            def refresh_methods():
                try:
                    values = load_inspection_method_options()
                except (RuntimeError, OSError) as error:
                    editor.configure(values=[])
                    messagebox.showerror("Inspection Methods", str(error), parent=self)
                    return
                editor.configure(values=values)

            editor.configure(postcommand=refresh_methods)
            editor.set(current_value)
        else:
            editor = ttk.Entry(self.tree)
            editor.insert(0, current_value)
        editor.place(x=x, y=y, width=width, height=height)
        editor.focus_set()
        self._cell_editor = (editor, selected, column_name)

        editor.bind("<Return>", lambda _event: self.close_cell_editor())
        editor.bind("<KP_Enter>", lambda _event: self.close_cell_editor())
        editor.bind("<Escape>", lambda _event: self.close_cell_editor(save=False))
        editor.bind("<FocusOut>", lambda _event: self.after_idle(self._cell_editor_focus_left, editor))
        if isinstance(editor, ttk.Combobox):
            editor.bind("<<ComboboxSelected>>", lambda _event: self.close_cell_editor())
            if choices is not None:
                editor.after_idle(self._post_cell_list, editor)

    def _post_cell_list(self, editor):
        if self._cell_editor and self._cell_editor[0] is editor and editor.winfo_ismapped():
            editor.tk.call("ttk::combobox::Post", str(editor))

    def _cell_editor_focus_left(self, editor):
        # An open Combobox list takes the focus; that is part of editing, not leaving the cell.
        focus = str(self.tk.call("focus"))
        if focus == str(editor) or focus.startswith(f"{editor}."):
            return
        if self._cell_editor and self._cell_editor[0] is editor:
            self.close_cell_editor()

    def close_cell_editor(self, save=True):
        """Save (or discard) and remove the open cell editor, if any."""
        if not getattr(self, "_cell_editor", None):
            return "break"
        editor, selected, column_name = self._cell_editor
        self._cell_editor = None
        if editor.winfo_exists():
            if save and self.tree.exists(selected):
                self.tree.set(selected, column_name, editor.get())
                if column_name == "type":
                    self._update_indicator_columns()
            editor.destroy()
        return "break"
