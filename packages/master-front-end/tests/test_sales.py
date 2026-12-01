from io import BytesIO
from pathlib import Path
import tkinter as tk

from docx import Document
import pytest

from customer_registry.customer_model import Contact, Customer
from customer_registry.persistence import CustomerStore
from master_front_end import sales, sales_documents as documents
from qms_common import database
from qms_common.document_store import DocumentStoreError, write_folder_tag


@pytest.fixture
def db_path(tmp_path):
    return database.create_database_file(tmp_path / "shop.sqlite3")


def test_bundled_template_and_populated_document():
    customer = Customer(
        name="Example & Sons", customer_code="EXAMPLE",
        contacts=[Contact(name="Active Person", role="Engineering", email="person@example.invalid"),
                  Contact(name="Former Person", inactive=True)],
    )
    template = Document(str(documents.TEMPLATE_PATH))
    assert "{{CUSTOMER_NAME}}" in "\n".join(p.text for p in template.paragraphs)
    doc = Document(BytesIO(documents.contact_document(customer)))
    text = "\n".join(p.text for p in doc.paragraphs)
    for expected in (
        customer.name, customer.customer_code, customer.entity_id, "Open Actions",
        "Standing Customer Requirements", "Contact Log", "Engineering Questions / Concerns",
        "Decisions & Commitments", "Next Actions", "Related Records",
    ):
        assert expected in text
    assert "{{" not in text
    assert len(doc.tables) == 3
    contacts = "\n".join(cell.text for row in doc.tables[0].rows for cell in row.cells)
    assert "Active Person" in contacts
    assert "Engineering" in contacts
    assert "Former Person" not in contacts
    assert len(template.tables[0].rows) == 1  # Master template stays blank.


def test_template_without_contacts_has_blank_row():
    doc = Document(BytesIO(documents.contact_document(Customer(name="Example"))))
    assert len(doc.tables[0].rows) == 2


def test_create_then_reopen_preserves_edits_and_customer_rename(db_path):
    customer = Customer(name="Example")
    path = documents.customer_notes_path(db_path, customer)
    assert path == db_path.parent / "Sales" / "Example" / documents.NOTES_NAME
    documents.open_or_create_notes(path, customer)
    doc = Document(str(path))
    doc.add_paragraph("Engineering confirmed the customer's requirement.")
    doc.save(path)
    saved = path.read_bytes()
    customer.name = "Renamed Company"
    assert documents.customer_notes_path(db_path, customer) == path
    assert documents.open_or_create_notes(path, customer) == path
    assert path.read_bytes() == saved


def test_duplicate_names_and_sanitized_names_never_share_notes(db_path):
    first = documents.customer_notes_path(db_path, Customer(name="Acme/West"))
    second = documents.customer_notes_path(db_path, Customer(name="Acme\\West"))
    third = documents.customer_notes_path(db_path, Customer(name="Acme/West"))
    assert first.parent.name == "Acme-West"
    assert second.parent.name == "Acme-West (2)"
    assert third.parent.name == "Acme-West (3)"


def test_existing_untagged_folder_is_not_adopted(db_path):
    folder = db_path.parent / "Sales" / "Example"
    folder.mkdir(parents=True)
    original = folder / documents.NOTES_NAME
    original.write_bytes(b"Unrelated existing notes")
    path = documents.customer_notes_path(db_path, Customer(name="Example"))
    assert path.parent.name == "Example (2)"
    assert original.read_bytes() == b"Unrelated existing notes"


def test_renamed_folder_is_found_and_duplicate_tags_reported(db_path):
    customer = Customer(name="Example")
    path = documents.customer_notes_path(db_path, customer)
    renamed = path.parent.with_name("Moved name")
    path.parent.rename(renamed)
    assert documents.customer_notes_path(db_path, customer) == renamed / documents.NOTES_NAME
    duplicate = renamed.with_name("Duplicate")
    duplicate.mkdir()
    write_folder_tag(duplicate, "sales_customer", customer.entity_id)
    with pytest.raises(DocumentStoreError, match="More than one"):
        documents.customer_notes_path(db_path, customer)


def test_database_locations_are_isolated(tmp_path):
    customer = Customer(name="Example")
    paths = []
    for name in ("first", "second"):
        folder = tmp_path / name
        folder.mkdir()
        db = database.create_database_file(folder / "shop.sqlite3")
        paths.append(documents.customer_notes_path(db, customer))
    assert paths[0].parent.parent != paths[1].parent.parent


@pytest.mark.parametrize("name", ["CON", "../", "A:B*?<>|", "NUL.txt"])
def test_windows_customer_folder_names_stay_under_sales(db_path, name):
    path = documents.customer_notes_path(db_path, Customer(name=name))
    assert path.parent.parent == db_path.parent / "Sales"
    assert all(char not in path.parent.name for char in '<>:"/\\|?*')


def test_missing_database_does_not_create_sales_folder(tmp_path):
    with pytest.raises(DocumentStoreError, match="database is unavailable"):
        documents.customer_notes_path(tmp_path / "missing.sqlite3", Customer(name="Example"))
    assert not (tmp_path / "Sales").exists()


def test_save_copy_preserves_current_edits_and_never_overwrites(db_path):
    customer = Customer(name="Example")
    source = documents.customer_notes_path(db_path, customer)
    documents.open_or_create_notes(source, customer)
    doc = Document(str(source))
    doc.add_paragraph("An existing customer conversation")
    doc.save(source)
    destination = source.with_name("Shared copy.docx")
    documents.save_notes_copy(source, destination, customer)
    assert destination.read_bytes() == source.read_bytes()
    with pytest.raises(FileExistsError):
        documents.save_notes_copy(source, destination, customer)
    with pytest.raises(FileExistsError):
        documents.save_notes_copy(source, source, customer)
    assert destination.read_bytes() == source.read_bytes()


def test_save_copy_before_default_exists_uses_template(db_path):
    customer = Customer(name="Example")
    source = documents.customer_notes_path(db_path, customer)
    destination = source.with_name("New copy.docx")
    documents.save_notes_copy(source, destination, customer)
    assert not source.exists()
    assert "Customer: Example" in "\n".join(p.text for p in Document(str(destination)).paragraphs)


def test_wrong_extension_and_unavailable_template_fail_explicitly(tmp_path, monkeypatch):
    with pytest.raises(DocumentStoreError, match=".docx"):
        documents.save_new_document(tmp_path / "notes.txt", b"content")
    monkeypatch.setattr(documents, "TEMPLATE_PATH", tmp_path / "missing.docx")
    with pytest.raises(DocumentStoreError, match="template could not be read"):
        documents.contact_document(Customer(name="Example"))
    monkeypatch.setattr(documents, "TEMPLATE_PATH", tmp_path / "corrupt.docx")
    documents.TEMPLATE_PATH.write_bytes(b"not a Word file")
    with pytest.raises(DocumentStoreError, match="template could not be read"):
        documents.contact_document(Customer(name="Example"))


def test_write_failure_cleans_up_only_new_file(tmp_path, monkeypatch):
    destination = tmp_path / "notes.docx"
    original_open = Path.open

    class FailedWrite:
        def __enter__(self):
            self.stream = original_open(destination, "xb")
            return self

        def __exit__(self, *_args):
            self.stream.close()

        def write(self, _content):
            self.stream.write(b"partial")
            raise OSError("Disk is full")

    monkeypatch.setattr(Path, "open", lambda *_a, **_k: FailedWrite())
    with pytest.raises(OSError, match="Disk is full"):
        documents.save_new_document(destination, b"complete contents")
    assert not destination.exists()


@pytest.fixture(scope="module")
def root():
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def frame(root, db_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", db_path)
    CustomerStore.save(Customer(name="Example", customer_code="EX"))
    CustomerStore.save(Customer(name="Inactive", inactive=True))
    CustomerStore.save(Customer(name="Supplier", is_customer=False, is_supplier=True))
    frame = sales.SalesFrame(root)
    yield frame
    frame.destroy()


def select_customer(frame):
    row = next(row for row in frame.customers.records if row["name"] == "Example")
    frame.customers.tree.selection_set(row["id"])
    frame._selection_changed()


def test_sales_selection_refresh_open_and_save_copy(frame, db_path, monkeypatch):
    opened = []
    monkeypatch.setattr(sales, "open_file", opened.append)
    assert frame.open_button.instate(["disabled"])
    assert [r["name"] for r in frame.customers.records] == ["Example"]
    select_customer(frame)
    assert not frame.open_button.instate(["disabled"])
    frame.open_button.invoke()
    path = db_path.parent / "Sales" / "Example" / documents.NOTES_NAME
    assert opened == [path.parent]
    assert path.parent.is_dir()
    assert not path.exists()
    documents.open_or_create_notes(path, frame._selected_customer())
    doc = Document(str(path))
    doc.add_paragraph("Keep these edits")
    doc.save(path)
    saved = path.read_bytes()
    project = path.with_name("2026-10-26 - Project.docx")
    project.write_bytes(saved)
    frame.open_folder()
    assert opened == [path.parent, path.parent]
    assert path.read_bytes() == saved
    assert project.read_bytes() == saved
    copy = path.with_name("A copy.docx")
    dialogs = []

    def save_dialog(**kwargs):
        dialogs.append(kwargs)
        return str(copy)

    monkeypatch.setattr(sales.filedialog, "asksaveasfilename", save_dialog)
    frame.save_copy()
    assert dialogs[0]["initialdir"] == str(path.parent)
    assert opened[-1] == copy
    assert copy.read_bytes() == saved
    frame.inactive_var.set(True)
    frame.refresh()
    assert [r["name"] for r in frame.customers.records] == ["Example", "Inactive"]


def test_save_as_cancel_does_not_create_or_open_document(frame, monkeypatch):
    select_customer(frame)
    monkeypatch.setattr(sales.filedialog, "asksaveasfilename", lambda **_kw: "")
    monkeypatch.setattr(sales, "open_file", lambda _path: pytest.fail("Nothing should open"))
    frame.save_copy()
    assert not list(database.get_database_path().parent.rglob("*.docx"))


def test_launch_failure_reports_saved_location(frame, monkeypatch):
    select_customer(frame)
    errors = []
    monkeypatch.setattr(sales.messagebox, "showerror", lambda *a, **_kw: errors.append(a[1]))

    def cannot_open(_path):
        raise OSError("No application is associated")

    monkeypatch.setattr(sales, "open_file", cannot_open)
    destination = database.get_database_path().parent / "Contact copy.docx"
    monkeypatch.setattr(sales.filedialog, "asksaveasfilename", lambda **_kw: str(destination))
    frame.save_copy()
    assert "document is saved at" in errors[0]
    assert "No application is associated" in errors[0]
    assert "Saved document:" in frame.status_var.get()
    assert list(database.get_database_path().parent.rglob("*.docx"))


def test_folder_open_does_not_require_template(frame, monkeypatch):
    select_customer(frame)
    opened = []
    monkeypatch.setattr(sales, "open_file", opened.append)
    monkeypatch.setattr(documents, "TEMPLATE_PATH", Path("missing-sales-template.docx"))
    frame.open_folder()
    assert opened == [database.get_database_path().parent / "Sales" / "Example"]
    assert not list(database.get_database_path().parent.rglob("*.docx"))


def test_folder_launch_failure_reports_error(frame, monkeypatch):
    select_customer(frame)
    errors = []
    monkeypatch.setattr(sales.messagebox, "showerror", lambda *a, **_kw: errors.append(a[1]))

    def cannot_open(_path):
        raise OSError("Explorer unavailable")

    monkeypatch.setattr(sales, "open_file", cannot_open)
    frame.open_folder()
    assert "Open customer folder failed" in errors[0]
    assert "Explorer unavailable" in errors[0]


def test_deleted_customer_is_not_used_from_cached_list(frame, monkeypatch):
    select_customer(frame)
    customer_id = frame.customers.tree.selection()[0]
    CustomerStore.delete(customer_id)
    errors = []
    monkeypatch.setattr(sales.messagebox, "showerror", lambda *a, **_kw: errors.append(a[1]))
    frame.open_folder()
    assert "no longer available" in errors[0]
    assert not (database.get_database_path().parent / "Sales").exists()


def test_sales_is_embedded_and_fits_scaled_shell(root, db_path, monkeypatch):
    from master_front_end.__main__ import _prepare_database
    from master_front_end.shell import MasterShell

    monkeypatch.setattr(database, "_database_path", db_path)
    _prepare_database(db_path)
    shell = MasterShell(root)
    try:
        root.deiconify()
        root.tk.call("tk", "scaling", 2.0)
        root.geometry("1000x600")
        shell.open_module("sales")
        root.update()
        content = shell._containers["sales"]
        assert isinstance(content.winfo_children()[0], sales.SalesFrame)
        viewport = shell._viewports["sales"]
        assert content.winfo_width() == viewport.canvas.winfo_width()
        assert content.winfo_height() >= content.winfo_reqheight()
        assert not viewport.horizontal_scrollbar.winfo_ismapped()
        viewport.canvas.yview_moveto(1)
        root.update()
        assert (content.winfo_rooty() + content.winfo_height()
                <= viewport.canvas.winfo_rooty() + viewport.canvas.winfo_height())
        shell.open_module("customer_registry")
        root.update()
        assert not viewport.winfo_ismapped()
        shell.open_module("sales")
        root.update()
        assert viewport.winfo_ismapped()
    finally:
        shell._cancel_backup()
        for child in root.winfo_children():
            child.destroy()
        root.withdraw()
