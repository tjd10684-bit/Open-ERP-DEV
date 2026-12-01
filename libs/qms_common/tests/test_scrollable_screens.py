import tkinter as tk
from tkinter import ttk

from qms_common.report_widgets import ScrollableTab, refit_scroll_area


def test_scroll_area_follows_rows_added_after_the_first_layout():
    root = tk.Tk()
    root.geometry("450x300")
    try:
        screen = ScrollableTab(root, padding=0)
        screen.pack(fill="both", expand=True)
        ttk.Frame(screen.content, width=300, height=400).pack()
        root.update()
        late = ttk.Frame(screen.content, width=300, height=60)
        late.pack()
        root.update()
        assert screen.content.winfo_height() < screen.content.winfo_reqheight()
        refit_scroll_area(late)
        root.update()
        assert screen.content.winfo_height() == screen.content.winfo_reqheight() == 460
        screen.canvas.yview_moveto(1)
        root.update()
        assert late.winfo_rooty() + late.winfo_height() <= screen.canvas.winfo_rooty() + screen.canvas.winfo_height()
    finally:
        root.destroy()


def test_scrollable_screen_reaches_bottom_and_right_and_hides_unused_bars():
    root = tk.Tk()
    root.geometry("450x300")
    try:
        screen = ScrollableTab(root, preserve_requested_size=True, padding=0)
        screen.pack(fill="both", expand=True)
        body = ttk.Frame(screen.content, width=900, height=800)
        body.pack()
        body.pack_propagate(False)
        button = ttk.Button(body, text="Bottom action")
        button.place(x=740, y=745, width=150, height=35)
        screen.bind_wheel()
        root.update()
        assert screen.scrollbar.winfo_ismapped()
        assert screen.horizontal_scrollbar.winfo_ismapped()
        screen.canvas.yview_moveto(1)
        screen.canvas.xview_moveto(1)
        root.update()
        assert button.winfo_rooty() >= screen.canvas.winfo_rooty()
        assert button.winfo_rooty() + button.winfo_height() <= screen.canvas.winfo_rooty() + screen.canvas.winfo_height()
        assert button.winfo_rootx() + button.winfo_width() <= screen.canvas.winfo_rootx() + screen.canvas.winfo_width()
        root.geometry("1100x950")
        root.update()
        assert not screen.scrollbar.winfo_ismapped()
        assert not screen.horizontal_scrollbar.winfo_ismapped()
        assert screen.canvas.yview() == (0.0, 1.0)
        assert screen.canvas.xview() == (0.0, 1.0)
    finally:
        root.destroy()


def test_wheel_binding_is_idempotent_and_preserves_table_scrolling():
    root = tk.Tk()
    root.geometry("450x300")
    try:
        screen = ScrollableTab(root, preserve_requested_size=True)
        screen.pack(fill="both", expand=True)
        label = ttk.Label(screen.content, text="Scroll the screen here")
        label.pack()
        tree = ttk.Treeview(screen.content, height=4)
        tree.pack()
        for number in range(40):
            tree.insert("", "end", text=str(number))
        ttk.Frame(screen.content, height=800, width=700).pack()
        screen.bind_wheel()
        root.update()
        binding = label.bind("<MouseWheel>")
        screen.bind_wheel()
        assert label.bind("<MouseWheel>") == binding
        label.event_generate("<MouseWheel>", delta=-120)
        root.update()
        assert screen.canvas.yview()[0] > 0
        label.event_generate("<Shift-MouseWheel>", delta=-120)
        root.update()
        assert screen.canvas.xview()[0] > 0
        screen.canvas.yview_moveto(0)
        screen.canvas.xview_moveto(0)
        root.update()
        tree.event_generate("<MouseWheel>", delta=-120)
        root.update()
        assert tree.yview()[0] > 0
        assert screen.canvas.yview()[0] == 0
    finally:
        root.destroy()


def test_keyboard_focus_reveals_controls_and_nested_scroll_areas_keep_their_bindings():
    root = tk.Tk()
    root.geometry("450x300")
    try:
        screen = ScrollableTab(root, preserve_requested_size=True)
        screen.pack(fill="both", expand=True)
        nested = ScrollableTab(screen.content)
        nested.pack()
        nested.bind_wheel()
        label = ttk.Label(nested.content, text="Nested scrolling")
        label.pack()
        nested.bind_wheel()
        original = label.bind("<MouseWheel>")
        ttk.Frame(screen.content, height=800).pack()
        button = ttk.Button(screen.content, text="Last action")
        button.pack()
        screen.bind_wheel()
        root.update()
        assert label.bind("<MouseWheel>") == original
        button.event_generate("<FocusIn>")
        root.update()
        assert screen.canvas.yview()[0] > 0
        assert button.winfo_rooty() + button.winfo_height() <= screen.canvas.winfo_rooty() + screen.canvas.winfo_height()
    finally:
        root.destroy()


def test_focus_on_layout_containers_does_not_scroll_module():
    root = tk.Tk()
    root.geometry("450x300")
    try:
        screen = ScrollableTab(root, preserve_requested_size=True, padding=0)
        screen.pack(fill="both", expand=True)
        body = ttk.Frame(screen.content, width=900, height=900)
        body.pack()
        body.pack_propagate(False)
        containers = [
            body, ttk.LabelFrame(body), ttk.Notebook(body), ttk.PanedWindow(body),
            tk.Frame(body), tk.LabelFrame(body), tk.PanedWindow(body),
        ]
        for widget in containers[1:]:
            widget.place(x=0, y=0, width=800, height=800)
        screen.bind_wheel()
        root.update()
        screen.canvas.yview_moveto(0.2)
        screen.canvas.xview_moveto(0.2)
        root.update()
        before = (screen.canvas.xview(), screen.canvas.yview())
        for widget in containers:
            widget.event_generate("<FocusIn>")
            root.update()
            assert (screen.canvas.xview(), screen.canvas.yview()) == before
    finally:
        root.destroy()


def test_partly_visible_scrollable_widgets_do_not_move_module_on_focus():
    root = tk.Tk()
    root.geometry("450x300")
    try:
        screen = ScrollableTab(root, preserve_requested_size=True, padding=0)
        screen.pack(fill="both", expand=True)
        body = ttk.Frame(screen.content, width=900, height=900)
        body.pack()
        body.pack_propagate(False)
        widgets = [ttk.Treeview(body), tk.Text(body), tk.Listbox(body), tk.Canvas(body)]
        for widget in widgets:
            widget.place(x=100, y=100, width=500, height=350)
        screen.bind_wheel()
        root.update()
        before = (screen.canvas.xview(), screen.canvas.yview())
        for widget in widgets:
            widget.event_generate("<FocusIn>")
            root.update()
            assert (screen.canvas.xview(), screen.canvas.yview()) == before
        screen.canvas.yview_moveto(0.25)
        screen.canvas.xview_moveto(0.25)
        root.update()
        before = (screen.canvas.xview(), screen.canvas.yview())
        for widget in widgets:
            widget.event_generate("<FocusIn>")
            root.update()
            assert (screen.canvas.xview(), screen.canvas.yview()) == before
    finally:
        root.destroy()


def test_focus_reveals_small_controls_only_as_far_as_needed():
    root = tk.Tk()
    root.geometry("450x300")
    try:
        screen = ScrollableTab(root, preserve_requested_size=True, padding=0)
        screen.pack(fill="both", expand=True)
        body = ttk.Frame(screen.content, width=900, height=900)
        body.pack()
        body.pack_propagate(False)
        entry = ttk.Entry(body)
        entry.place(x=20, y=20, width=150, height=25)
        button = ttk.Button(body, text="Off-screen action")
        button.place(x=600, y=600, width=150, height=35)
        screen.bind_wheel()
        root.update()
        before = (screen.canvas.xview(), screen.canvas.yview())
        entry.event_generate("<FocusIn>")
        root.update()
        assert (screen.canvas.xview(), screen.canvas.yview()) == before
        button.event_generate("<FocusIn>")
        root.update()
        assert abs(button.winfo_rooty() + button.winfo_height()
                   - screen.canvas.winfo_rooty() - screen.canvas.winfo_height()) <= 1
        assert abs(button.winfo_rootx() + button.winfo_width()
                   - screen.canvas.winfo_rootx() - screen.canvas.winfo_width()) <= 1
        entry.event_generate("<FocusIn>")
        root.update()
        assert abs(entry.winfo_rooty() - screen.canvas.winfo_rooty()) <= 1
        assert abs(entry.winfo_rootx() - screen.canvas.winfo_rootx()) <= 1
    finally:
        root.destroy()


def test_offscreen_oversized_table_is_revealed_without_repeated_jumps():
    root = tk.Tk()
    root.geometry("450x300")
    try:
        screen = ScrollableTab(root, preserve_requested_size=True, padding=0)
        screen.pack(fill="both", expand=True)
        body = ttk.Frame(screen.content, width=1200, height=1200)
        body.pack()
        body.pack_propagate(False)
        tree = ttk.Treeview(body)
        tree.place(x=600, y=600, width=500, height=500)
        screen.bind_wheel()
        root.update()
        tree.event_generate("<FocusIn>")
        root.update()
        assert abs(tree.winfo_rooty() - screen.canvas.winfo_rooty()) <= 1
        assert abs(tree.winfo_rootx() - screen.canvas.winfo_rootx()) <= 1
        before = (screen.canvas.xview(), screen.canvas.yview())
        tree.event_generate("<FocusIn>")
        root.update()
        assert (screen.canvas.xview(), screen.canvas.yview()) == before
    finally:
        root.destroy()
