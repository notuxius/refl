"""Appearance settings and ttk palettes for the Relf desktop window."""

from contextlib import suppress
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
from pathlib import Path
import tempfile
import tkinter as tk
from tkinter import ttk

from shelf_checkboxes import style_checkboxes
from shelf_focus import arrow_focus, tab_focus
from shelf_icons import make_icon, paint_triangle
from shelf_text import TREE_TEXT_PAD

THEME_MODES = ("System", "Light", "Dark")
WINDOW_SIDE_PADDING = 22
BUTTON_GAP = 8
NAV_ICON_INSET = 12
ARROW_UP = "▲"
ARROW_DOWN = "▼"
SORT_CHEVRON_UP = "RelfSortUp"
SORT_CHEVRON_DOWN = "RelfSortDown"
HEADING_FONT = ("Segoe UI Semibold", 9)


@dataclass(frozen=True)
class Palette:
    canvas: str
    surface: str
    subtle: str
    line: str
    text: str
    muted: str
    accent: str
    on_accent: str
    hover_accent: str
    selection: str
    is_dark: bool = False
    tab_indicator: str = ""

    @property
    def error(self):
        return "#f5afa6" if self.is_dark else "#a12d26"


LIGHT = Palette("#f8f9f7", "#ffffff", "#eff2ef", "#d8dedb", "#202c2a",
                "#536460", "#096b60", "#ffffff", "#07594f", "#d8eee6")
DARK = Palette("#10171c", "#19232b", "#24313a", "#384951", "#e9f1f4",
               "#adc0c9", "#85ddc7", "#102922", "#a9eddb", "#28493f", is_dark=True)
DEFAULT_PALETTE = "Slate mint"
PALETTES = {
    "OLED mint": {
        "Light": Palette("#ffffff", "#fbfffc", "#e9f6ee", "#b9d7c6", "#102b20",
                         "#456655", "#006444", "#ffffff", "#005137", "#ccefdc"),
        "Dark": Palette("#000000", "#080c0b", "#121a17", "#35443d", "#eff4f1",
                        "#a7bdb2", "#85ddc7", "#102922", "#a9eddb", "#1d3b32", is_dark=True),
    },
    "Pure carbon": {
        "Light": Palette("#ffffff", "#ffffff", "#f1f1f1", "#c8c8c8", "#101010",
                         "#525252", "#202020", "#ffffff", "#000000", "#dfdfdf"),
        "Dark": Palette("#000000", "#000000", "#141414", "#414141", "#f1f1f1",
                        "#b2b2b2", "#dedede", "#161616", "#f5f5f5", "#303030", is_dark=True),
    },
    "Soft graphite": {
        "Light": Palette("#f2f2f2", "#fafafa", "#e7e7e7", "#c4c4c4", "#292929",
                         "#545454", "#585858", "#fafafa", "#464646", "#d6d6d6"),
        "Dark": Palette("#0c0c0c", "#171717", "#242424", "#4d4d4d", "#dfdfdf",
                        "#adadad", "#484848", "#fafafa", "#585858", "#353535",
                        is_dark=True, tab_indicator="#dfdfdf"),
    },
    "Blue ink": {
        "Light": Palette("#f3f7fe", "#ffffff", "#e8effa", "#c5d2e4", "#192d49",
                         "#4e617e", "#295da5", "#ffffff", "#204c89", "#d3e4fc"),
        "Dark": Palette("#020305", "#080b10", "#121720", "#343f50", "#edf1f8",
                        "#acbacd", "#72a8ff", "#08182f", "#a2c7ff", "#1a3154", is_dark=True),
    },
    "Warm amber": {
        "Light": Palette("#fcf7ed", "#fffdf8", "#f4eddf", "#d8cbb7", "#392b18",
                         "#695a43", "#845000", "#ffffff", "#6b4000", "#f4dfba"),
        "Dark": Palette("#050402", "#0d0b08", "#19160f", "#474034", "#f6f0e4",
                        "#c3b8a4", "#f3b751", "#251907", "#ffd48a", "#3c2d16", is_dark=True),
    },
    DEFAULT_PALETTE: {"Light": LIGHT, "Dark": DARK},
    "Orchid": {
        "Light": Palette("#f8f5fc", "#fefcff", "#f0eaf7", "#d5c8e4", "#31233f",
                         "#665373", "#754393", "#ffffff", "#603477", "#e6d9f3"),
        "Dark": Palette("#18131d", "#231c2b", "#302538", "#51445c", "#f2ebf7",
                        "#c6b5d2", "#d4a8ef", "#301b40", "#e5c0fa", "#473151", is_dark=True),
    },
    "Rosewood": {
        "Light": Palette("#fcf5f3", "#fffdfb", "#f6eae6", "#decac5", "#3f2526",
                         "#765653", "#944451", "#ffffff", "#793541", "#f3d7d4"),
        "Dark": Palette("#1b1414", "#281d1e", "#372729", "#594045", "#f6ebea",
                        "#d2b5b5", "#eeaaa9", "#3c1d20", "#f8c6c2", "#503135", is_dark=True),
    },
}


def preference_path():
    base = os.environ.get("LOCALAPPDATA") or Path.home() / ".config"
    legacy = Path(base) / "ReleaseShelf"
    directory = legacy if legacy.is_dir() else Path(base) / "Relf"
    return directory / "appearance.txt"


def read_appearance(path):
    try:
        settings = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return "System", DEFAULT_PALETTE
    # Older releases wrote only the mode.
    mode = settings[0].strip() if settings else ""
    palette_name = settings[1].strip() if len(settings) > 1 else ""
    if palette_name == "Current mint":
        palette_name = DEFAULT_PALETTE
    return (mode if mode in THEME_MODES else "System",
            palette_name if palette_name in PALETTES else DEFAULT_PALETTE)


def write_appearance(path, mode, palette_name):
    write_preference(path, f"{mode}\n{palette_name}\n")


def write_preference(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
    try:
        temp.write_text(text, encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def read_mode(path):
    return read_appearance(path)[0]


def write_mode(path, mode):
    write_appearance(path, mode, read_appearance(path)[1])


def system_mode():
    if os.name == "nt":
        import winreg
        settings = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, settings) as key:
                light, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return "Light" if light else "Dark"
        except OSError:
            pass
    return "Light"


def style_titlebar(root, dark, *, palette=None):
    if os.name == "nt":
        # Tk's wm frame is the native top-level HWND once the window is mapped.
        hwnd = wintypes.HWND(int(root.tk.call("wm", "frame", root._w), 0))
        set_attribute = ctypes.windll.dwmapi.DwmSetWindowAttribute
        value = ctypes.c_int(dark)
        set_attribute(hwnd, 20, ctypes.byref(value), ctypes.sizeof(value))
        if palette is not None:
            # Windows 11 accepts explicit caption and text colors, even when its theme differs.
            for attribute, color in ((35, palette.surface), (36, palette.text)):
                value = wintypes.COLORREF(int.from_bytes(bytes.fromhex(color[1:]), "little"))
                set_attribute(hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value))


def work_area(window, *, bounds=None):
    if os.name == "nt":
        class MonitorInfo(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("monitor", wintypes.RECT),
                        ("work", wintypes.RECT), ("flags", wintypes.DWORD)]

        user32 = ctypes.windll.user32
        if bounds is None:
            user32.MonitorFromWindow.restype = wintypes.HANDLE
            monitor = user32.MonitorFromWindow(wintypes.HWND(window.winfo_id()), 2)
        else:
            x, y, width, height = bounds
            rect = wintypes.RECT(x, y, x + width, y + height)
            user32.MonitorFromRect.restype = wintypes.HANDLE
            monitor = user32.MonitorFromRect(ctypes.byref(rect), 2)
        info = MonitorInfo()
        info.size = ctypes.sizeof(info)
        if user32.GetMonitorInfoW(wintypes.HANDLE(monitor), ctypes.byref(info)):
            return info.work.left, info.work.top, info.work.right, info.work.bottom
    return 0, 0, window.winfo_screenwidth(), window.winfo_screenheight()


def initial_geometry(window, width, height, *, parent=None):
    window.update_idletasks()
    left, top, right, bottom = work_area(parent or window)
    # Leave room for the window frame and title bar around Tk's client dimensions.
    margin = round(window.winfo_fpixels("0.15i"))
    available_width = right - left - 2 * margin
    available_height = bottom - top - 4 * margin
    width = min(max(width, window.winfo_reqwidth()), available_width)
    height = min(max(height, window.winfo_reqheight()), available_height)
    x, y = left + (available_width - width) // 2, top + (available_height - height) // 2
    if parent is not None:
        x = parent.winfo_rootx() + (parent.winfo_width() - width) // 2
        y = parent.winfo_rooty() + (parent.winfo_height() - height) // 2
    x = max(left, min(x, left + available_width - width))
    y = max(top, min(y, top + available_height - height))
    window.geometry(f"{width}x{height}+{x}+{y}")
    return width, height


def style_heading_dividers(style, color):
    element = "Relf.headingDivider"
    bottom = "Relf.headingBottom"
    right_line = "RelfHeadingRightLine"
    bottom_line = "RelfHeadingBottomLine"
    if element not in style.element_names():
        blank = "RelfHeadingBlank"
        # ttk tiles image elements. Paint typical heading edges in one blit
        # while keeping their requested thickness and minimum length at 1 px.
        for image, width, height in ((blank, 1, 64), (right_line, 1, 64), (bottom_line, 256, 1)):
            style.tk.call("image", "create", "photo", image, "-width", width, "-height", height)
        style.element_create(element, "image", blank, ("alternate", right_line), height=1)
        style.element_create(bottom, "image", bottom_line, width=1)
        style.layout("Treeview.Heading", [
            ("Treeheading.cell", {"sticky": "nsew"}),
            ("Treeheading.border", {"sticky": "nsew", "children": [
                ("Treeheading.padding", {"sticky": "nsew", "children": [
                    ("Treeheading.label", {"sticky": "we"})]})]}),
            (element, {"sticky": "nse"}),
            (bottom, {"sticky": "sew"})])
    style.tk.call(right_line, "put", color, "-to", 0, 0, 1, 64)
    style.tk.call(bottom_line, "put", color, "-to", 0, 0, 256, 1)


def style_sort_chevrons(style, color):
    images = style.tk.call("image", "names")
    for image, name in ((SORT_CHEVRON_UP, "list_chevron_up"), (SORT_CHEVRON_DOWN, "list_chevron_down")):
        if image not in images:
            style.tk.call("image", "create", "photo", image, "-width", 13, "-height", 6)
        chevron = make_icon(style.master, name, color, 20)
        # The four transparent pixels on the left separate the icon from its caption.
        style.tk.call(image, "copy", str(chevron), "-from", 9, 7, 18, 13, "-to", 4, 0,
                      "-compositingrule", "set")


def bind_button_badge(button, badge, sync):
    for event in ("<Enter>", "<Leave>", "<ButtonPress-1>", "<ButtonRelease-1>"):
        badge.bind(event, lambda e, seq=event: button.event_generate(
            seq, x=e.x_root - button.winfo_rootx(), y=e.y_root - button.winfo_rooty(), state=e.state))
    # ttk's class bindings set the button state after widget bindings run.
    for event in ("<Enter>", "<Leave>", "<FocusIn>", "<FocusOut>",
                  "<ButtonPress-1>", "<ButtonRelease-1>", "<space>", "<<Invoke>>"):
        button.bind(event, lambda _: button.after_idle(sync), add="+")

def style_dropdowns(style, palette):
    combo_arrow = "Relf.comboArrow"
    down, up = "RelfDropdownDown", "RelfDropdownUp"
    field, hover = "RelfComboField", "RelfComboHover"
    focused = "RelfDropdownFocus"
    if combo_arrow not in style.element_names():
        for image in (down, up):
            style.tk.call("image", "create", "photo", image, "-width", 9, "-height", 6)
        style.element_create(combo_arrow, "image", down, ("pressed", up), width=31, sticky="")
        style.configure("DropdownArrow.TLabel", image=down)
        style.map("DropdownArrow.TLabel", image=[("selected", up)])
        # A square, fully painted field avoids clam's exposed corner pixels.
        for image in (field, hover, focused):
            style.tk.call("image", "create", "photo", image, "-width", 64, "-height", 32)
        combo_field = "Relf.comboField"
        style.element_create(combo_field, "image", field, ("active", "!focus", "!pressed", hover),
                             border=1, width=1, height=1, sticky="nsew")
        style.layout("TCombobox", [(combo_field, {"sticky": "nswe", "children": [
            (combo_arrow, {"side": "right", "sticky": ""}),
            ("Combobox.padding", {"sticky": "nswe", "children": [
                ("Combobox.textarea", {"sticky": "nswe"})]})]})])
        entry_field = "Relf.entryField"
        # Keep clam's two-pixel inset around the text and spin buttons.
        style.element_create(entry_field, "image", field, ("disabled", hover),
                             border=1, padding=2, width=1, height=1, sticky="nsew")
        style.layout("TEntry", [(entry_field, style.layout("TEntry")[0][1])])
        style.layout("TMenubutton", [("Menubutton.border", {"sticky": "nswe", "children": [
            ("Menubutton.focus", {"sticky": "nswe", "children": [
                ("Menubutton.padding", {"sticky": "we", "children": [
                    ("Menubutton.label", {"side": "left", "sticky": ""})]})]})]})])
        menu_field = "Relf.languageField"
        # Match the More button's vertical inset while keeping the square outline.
        style.element_create(menu_field, "image", field, ("disabled", hover), ("selected", field),
                             ("pressed", focused), ("focus", focused), ("active", hover),
                             border=1, padding=(1, 2), width=1, height=1, sticky="nsew")
        style.layout("LanguagePicker.TMenubutton", [(menu_field, style.layout("TMenubutton")[0][1])])
    for image, name in ((down, "list_chevron_down"), (up, "list_chevron_up")):
        chevron = make_icon(style.master, name, palette.muted, 20)
        style.tk.call(image, "copy", str(chevron), "-from", 9, 7, 18, 13, "-compositingrule", "set")
    for image, fill in ((field, palette.surface), (hover, palette.subtle), (focused, palette.selection)):
        style.tk.call(image, "put", palette.line, "-to", 0, 0, 64, 32)
        style.tk.call(image, "put", fill, "-to", 1, 1, 63, 31)


def style_spinbox_arrows(style, palette):
    up, down = "RelfSpinUp", "RelfSpinDown"
    width, height = 23, 9
    center = width // 2
    call = style.tk.call
    if "Relf.uparrow" not in style.element_names():
        for image, element in ((up, "Relf.uparrow"), (down, "Relf.downarrow")):
            call("image", "create", "photo", image, "-width", width, "-height", height)
            style.element_create(element, "image", image)
        style.layout("TSpinbox", [("Relf.entryField", {"side": "top", "sticky": "we", "children": [
            ("null", {"side": "right", "sticky": "", "children": [
                ("Relf.uparrow", {"side": "top", "sticky": "e"}),
                ("Relf.downarrow", {"side": "bottom", "sticky": "e"})]}),
            ("Spinbox.padding", {"sticky": "nsew", "children": [
                ("Spinbox.textarea", {"sticky": "nsew"})]})]})])
    # Keep clam's 9 px button height and 5×3 px triangles while widening the hit areas.
    for image in (up, down):
        call(image, "put", palette.line, "-to", 1, 0, width - 1, height)
        call(image, "put", palette.line, "-to", 0, 1, width, height - 1)
        call(image, "put", palette.surface, "-to", 1, 1, width - 1, height - 1)
        paint_triangle(style.tk, image, palette.muted, center, 3, 3, down=image == down)


def combobox(parent, **options):
    field = ttk.Combobox(parent, height=10, **options)
    style = ttk.Style(parent)
    popup = field.tk.call("ttk::combobox::PopdownWindow", field)
    frame = f"{popup}.f"
    call = field.tk.call
    # Clear Tk's automatic text selection before widget callbacks can repaint the form.
    selection_tag = "RelfComboboxSelection"
    field.bindtags((selection_tag, *field.bindtags()))
    call("bind", selection_tag, "<<ComboboxSelected>>", "%W instate readonly {%W selection clear}")
    call(frame, "configure", "-style", "Surface.TFrame")
    call("grid", "configure", frame, "-padx", 1, "-pady", (0, 1))
    listing = f"{frame}.l"
    scrollbar = f"{frame}.sb"
    call(scrollbar, "configure", "-style", "Combobox.Vertical.TScrollbar")
    call("grid", "configure", scrollbar, "-padx", 0)

    def join_popup():
        below = call("winfo", "rooty", popup) >= field.winfo_rooty()
        call("grid", "configure", frame, "-pady", (0, 1) if below else (1, 0))

    call("bind", popup, "<Configure>", field.register(join_popup))

    displayed_values = call(listing, "cget", "-listvariable")

    def pad_labels(*_):
        labels = field.tk.splitlist(call("set", displayed_values))
        call("set", displayed_values, tuple(f"\u2003{label}" for label in labels))

    # Tk commits rows by index, so only indent the displayed labels.
    call("trace", "add", "variable", displayed_values, "write", field.register(pad_labels))

    def style_popup():
        # Tk builds the popup with a classic listbox outside the ttk style system.
        if field.instate(("readonly",)):
            field.selection_clear()
        call(popup, "configure", "-background", style.lookup("Line.TFrame", "background"))
        call(listing, "configure", "-font", field.cget("font"),
             "-background", style.lookup("TCombobox", "fieldbackground"),
             "-foreground", style.lookup("TCombobox", "foreground"),
             "-selectbackground", style.lookup("LanguageItem.TButton", "background", ("focus",)),
             "-selectforeground", style.lookup("TCombobox", "selectforeground", ("focus",)),
             "-borderwidth", 5, "-relief", "flat", "-selectborderwidth", 0)

    field.configure(postcommand=style_popup)
    return field


def style_editor_tabs(style, palette):
    tab = "Editor.TNotebook.Tab"
    face = "Relf.editorTab"
    normal, hover, selected, focused = "RelfTabNormal", "RelfTabHover", "RelfTabSelected", "RelfTabFocused"
    if face not in style.element_names():
        # Tk tiles the image for every repaint. Cover a typical tab in one or
        # two blits while letting the caption determine the actual tab size.
        for image in (normal, hover, selected, focused):
            style.tk.call("image", "create", "photo", image, "-width", 128, "-height", 48)
        style.element_create(face, "image", normal, ("selected", "focus", focused),
                             ("selected", selected), ("active", hover),
                             width=1, height=4, border=(0, 0, 0, 3), padding=(0, 0, 0, 3), sticky="nsew")
        style.layout(tab, [(face, {"sticky": "nsew", "children": [
            ("Notebook.padding", {"sticky": "nsew", "children": [
                ("Notebook.focus", {"sticky": "nsew", "children": [
                    ("Notebook.label", {"sticky": ""})]})]})]})])
    for image, fill in ((normal, palette.canvas), (hover, palette.subtle),
                        (selected, palette.selection), (focused, palette.line)):
        style.tk.call(image, "put", fill, "-to", 0, 0, 128, 48)
    for image in (selected, focused):
        style.tk.call(image, "put", palette.tab_indicator or palette.accent, "-to", 0, 45, 128, 48)
    style.configure("Editor.TNotebook", tabmargins=0, background=palette.canvas, bordercolor=palette.line,
                    lightcolor=palette.canvas, darkcolor=palette.canvas)
    padding = (15, 8)
    style.configure(tab, padding=padding, font=("Segoe UI Semibold", 10), foreground=palette.muted)
    # Clam normally changes the padding on selection, which moves the neighboring tabs.
    style.map(tab, padding=[("selected", padding)], foreground=[("selected", palette.text), ("active", palette.text)])


def bind_focus_input(root):
    tag = "RelfFocusInput"
    arrows = "RelfArrowFocus"
    tabs = "RelfTabFocus"
    keyboard = False

    def watch(widget):
        tags = root.tk.call("bindtags", str(widget))
        if tag not in tags:
            # Let specific widget bindings, such as Down on More, run first.
            if isinstance(widget, (ttk.Button, ttk.Checkbutton, ttk.Radiobutton)):
                tags = (tags[0], arrows, *tags[1:])
            elif isinstance(widget, tk.Text):
                tags = (tags[0], tabs, *tags[1:])
            root.tk.call("bindtags", str(widget), (tag, *tags))

    def mark_focus(widget, visible):
        if isinstance(widget, ttk.Widget):
            widget.state(["user1" if visible else "!user1"])

    def input_changed(event):
        nonlocal keyboard
        from_keyboard = event.type == tk.EventType.KeyPress
        if from_keyboard and event.keysym.removesuffix("_L").removesuffix("_R") in {
            "Shift", "Control", "Alt", "Meta", "Super", "Caps_Lock", "Num_Lock", "Scroll_Lock", "ISO_Level3_Shift",
        }:
            return
        if keyboard != from_keyboard:
            keyboard = from_keyboard
            with suppress(KeyError):  # Tk can focus a combobox listbox created in Tcl.
                mark_focus(root.focus_get(), keyboard)

    # Handle input before widget bindings that can consume it, including in popups.
    watch(root)
    root.bind_all("<Map>", lambda event: watch(event.widget), add="+")
    root.bind_class(tag, "<KeyPress>", input_changed)
    root.bind_class(tag, "<ButtonPress>", input_changed)
    root.bind_class(tag, "<FocusIn>", lambda event: mark_focus(event.widget, keyboard))
    root.bind_class(tag, "<FocusOut>", lambda event: mark_focus(event.widget, False))
    for key in ("Up", "Down", "Left", "Right"):
        root.bind_class(arrows, f"<{key}>", arrow_focus)
    root.bind_class(tabs, "<<NextWindow>>", lambda event: tab_focus(event.widget, 1))
    root.bind_class(tabs, "<<PrevWindow>>", lambda event: tab_focus(event.widget, -1))


def style_focus_outlines(style, palette):
    blank, outline, on_accent = "RelfFocusBlank", "RelfFocusOutline", "RelfFocusOnAccent"
    width, height = 256, 48
    if "focus" not in style.element_names():
        for image in (blank, outline, on_accent):
            style.tk.call("image", "create", "photo", image, "-width", width, "-height", height)
        # Keep Tk's one-pixel focus padding in both input modes.
        geometry = dict(border=1, padding=1, width=2, height=2, sticky="nsew")
        style.element_create("focus", "image", blank, ("focus", "user1", outline), **geometry)
        style.element_create("Toolbutton.focus", "image", blank,
                             ("selected", "focus", "user1", on_accent), ("focus", "user1", outline), **geometry)
        style.element_create("Relf.accentFocus", "image", blank, ("focus", "user1", on_accent), **geometry)
        layout = style.layout("TButton")
        children = layout[0][1]["children"]
        children[0] = ("Relf.accentFocus", children[0][1])
        style.layout("Primary.TButton", layout)
        bind_focus_input(style.master._root())
    for image, color in ((outline, palette.tab_indicator or palette.accent), (on_accent, palette.on_accent)):
        for edge in ((0, 0, width, 1), (0, height - 1, width, height),
                     (0, 1, 1, height - 1), (width - 1, 1, width, height - 1)):
            style.tk.call(image, "put", color, "-to", *edge)


def style_widgets(s, p):
    style_focus_outlines(s, p)
    s.configure(".", background=p.canvas, foreground=p.text, font=("Segoe UI", 10),
                bordercolor=p.line, lightcolor=p.surface, darkcolor=p.surface,
                troughcolor=p.canvas)
    s.configure("Surface.TFrame", background=p.surface)
    s.configure("TSizegrip", background=p.surface)
    s.configure("Line.TFrame", background=p.line)
    s.configure("Sidebar.TFrame", background=p.subtle)
    s.configure("SidebarHint.TLabel", background=p.text, foreground=p.surface, padding=(7, 4),
                font=("Segoe UI", 9))
    s.configure("Title.TLabel", background=p.canvas, font=("Segoe UI Semibold", 24))
    s.configure("Subtitle.TLabel", background=p.canvas, foreground=p.muted)
    s.configure("Empty.TLabel", background=p.surface, font=("Segoe UI Semibold", 13))
    s.configure("Brand.TLabel", background=p.surface, font=("Segoe UI Semibold", 15))
    s.configure("Muted.TLabel", foreground=p.muted)
    s.configure("EditorError.TLabel", foreground=p.error)
    s.configure("TEntry", fieldbackground=p.surface, foreground=p.text, insertcolor=p.text,
                selectbackground=p.selection, selectforeground=p.text, padding=5)
    s.map("TEntry", fieldbackground=[("disabled", p.subtle)])
    dropdown_inset = 5
    # The combo field's border inset is one pixel smaller than the entry's.
    s.configure("TCombobox", fieldbackground=p.surface, foreground=p.text, insertcolor=p.text,
                selectbackground=p.selection, selectforeground=p.text, padding=(8, dropdown_inset + 1),
                postoffset=(0, 1, 0, -2))  # Overlap the field outline by 1 px in either direction.
    s.map("TCombobox", fieldbackground=[("disabled", p.subtle)], foreground=[])
    # Blend clam's bevel into the fill and keep the dropdown edge neutral.
    s.configure("TMenubutton", padding=(10, 7, "23p", 7), background=p.surface, borderwidth=1,
                bordercolor=p.line, lightcolor=p.surface, darkcolor=p.surface)
    menu_fill = [("disabled", p.subtle), ("selected", p.surface), ("pressed", p.selection),
                 ("focus", p.selection), ("active", p.subtle)]
    s.map("TMenubutton", background=menu_fill, lightcolor=menu_fill, darkcolor=menu_fill,
          foreground=[("disabled", p.muted)])
    s.configure("DropdownArrow.TLabel", background=p.surface)
    s.map("DropdownArrow.TLabel", background=menu_fill)
    style_dropdowns(s, p)
    style_spinbox_arrows(s, p)
    s.configure("More.TMenubutton", space=6)
    s.configure("LanguagePicker.TMenubutton", space=9, font=("Segoe UI Semibold", 10))
    s.layout("LanguageItem.TButton", [("Button.border", {"sticky": "nsew", "border": 1,
              "children": [("Button.padding", {"sticky": "nsew"})]})])
    menu_hover = p.line
    item_fill = [("focus", menu_hover), ("selected", p.selection)]
    s.configure("LanguageItem.TButton", padding=(3, 4), background=p.surface, bordercolor=p.surface,
                lightcolor=p.surface, darkcolor=p.surface, relief="solid", borderwidth=1)
    s.map("LanguageItem.TButton", background=item_fill, lightcolor=item_fill, darkcolor=item_fill,
          bordercolor=item_fill)
    s.configure("Native.Language.TLabel", font=("Segoe UI Semibold", 10), foreground=p.text)
    s.configure("English.Language.TLabel", font=("Segoe UI", 9), foreground=p.muted)
    for label in ("Native.Language.TLabel", "English.Language.TLabel"):
        s.configure(label, background=p.surface)
        s.map(label, background=item_fill)
    s.configure("Indicator.Language.TLabel", background=p.surface)
    s.map("Indicator.Language.TLabel", background=[("selected", p.tab_indicator or p.accent), ("focus", menu_hover)])
    s.layout("Search.TEntry", [("Entry.padding", {"sticky": "nswe", "children": [
        ("Entry.textarea", {"sticky": "nswe"})
    ]})])
    # Leave room for the clear icon inside the entry's right edge.
    s.configure("Search.TEntry", background=p.surface, fieldbackground=p.surface, padding=(2, 5, 26, 5))
    for style in ("Search.TEntry", "Search.Surface.TFrame", "Search.Small.TLabel"):
        s.map(style, background=[("alternate", p.selection)])
    s.map("Search.Command.TButton", background=[("alternate", "!focus", "!pressed", "!active", p.selection)])
    style_editor_tabs(s, p)
    s.configure("Small.TLabel", background=p.surface, foreground=p.muted, font=("Segoe UI", 9))
    s.configure("Footer.TLabel", background=p.surface, foreground=p.text, font=("Segoe UI Semibold", 9))
    progress_fill = p.tab_indicator or p.accent
    s.configure("Download.Horizontal.TProgressbar", background=progress_fill, troughcolor=p.subtle,
                bordercolor=p.line, lightcolor=progress_fill, darkcolor=progress_fill, thickness=8)
    s.configure("Detail.TLabel", background=p.surface, font=("Segoe UI Semibold", 13))
    s.configure("TButton", background=p.surface, padding=(12, 7), borderwidth=1, relief="flat")
    s.map("TButton", background=[("disabled", p.subtle), ("pressed", p.selection), ("focus", p.selection),
                                 ("active", p.subtle)], foreground=[("disabled", p.muted)], bordercolor=[])
    s.configure("Primary.TButton", background=p.accent, foreground=p.on_accent, width=-1, space=7,
                font=("Segoe UI Semibold", 10), bordercolor=p.accent, lightcolor=p.accent, darkcolor=p.accent)
    primary_fill = [("disabled", p.subtle), ("pressed", p.hover_accent), ("focus", p.hover_accent),
                    ("active", p.hover_accent)]
    s.map("Primary.TButton", background=primary_fill, foreground=[("disabled", p.muted)],
          bordercolor=primary_fill,
          lightcolor=primary_fill, darkcolor=primary_fill)

    flat_button = [("Button.padding", {"sticky": "nswe", "children": [
        ("Button.label", {"sticky": "nswe"})
    ]})]
    s.layout("Command.TButton", flat_button)
    s.configure("Command.TButton", width=-1, background=p.surface, space=6, padding=(8, 7))
    s.map("Command.TButton", background=[("disabled", p.surface), ("pressed", p.selection),
                                         ("focus", p.line), ("active", p.subtle)], foreground=[("disabled", p.muted)])
    s.configure("Footer.Command.TButton", font=s.lookup("Footer.TLabel", "font"))
    s.layout("AppMenu.TButton", flat_button)
    s.configure("AppMenu.TButton", anchor="w", width=-1, padding=(11, 7, 22, 7), space=10,
                background=p.surface, foreground=p.text)
    s.map("AppMenu.TButton", background=[("disabled", p.surface), ("focus", menu_hover)],
          foreground=[("disabled", p.muted)])
    style_checkboxes(s, p)
    s.configure("AppMenu.TCheckbutton", padding=(7, 6, 16, 6), background=p.surface, foreground=p.text)
    s.map("AppMenu.TCheckbutton", background=[("focus", menu_hover), ("active", menu_hover)],
          foreground=[("disabled", p.muted)])
    s.layout("Nav.TButton", flat_button)
    # Reserve space for the overlaid count while allowing translated labels to grow.
    s.configure("Nav.TButton", background=p.subtle, anchor="w", width=-1, space=9,
                padding=(NAV_ICON_INSET, 9, 38, 9))
    s.configure("Compact.Nav.TButton", anchor="center", width=-1, padding=(NAV_ICON_INSET, 9))
    # Keep the selected hue visible when the same item also has keyboard focus.
    base_rgb, text_rgb = s.master.winfo_rgb(p.selection), s.master.winfo_rgb(p.text)
    selected_focus = "#" + "".join(f"{(4 * base + ink) // (5 * 257):02x}" for base, ink in zip(base_rgb, text_rgb))
    nav_background = [("disabled", p.subtle), ("selected", "focus", selected_focus), ("selected", p.selection),
                      ("pressed", p.selection), ("focus", p.line), ("active", p.surface)]
    nav_foreground = [("disabled", p.line), ("selected", p.text)]
    s.map("Nav.TButton", background=nav_background, foreground=nav_foreground)
    s.configure("Count.Nav.TLabel", background=p.subtle, foreground=p.muted, font=("Segoe UI Semibold", 9))
    s.map("Count.Nav.TLabel", background=nav_background, foreground=nav_foreground)
    s.configure("Theme.Toolbutton", background=p.subtle, foreground=p.muted,
                padding=(11, 5), space=6, relief="flat", borderwidth=0)
    s.map("Theme.Toolbutton", background=[("selected", "focus", p.hover_accent), ("selected", p.accent),
                                          ("focus", p.line), ("active", p.selection)],
          foreground=[("selected", p.on_accent), ("focus", p.text), ("active", p.text)], relief=[])
    s.configure("Palette.Theme.Toolbutton", anchor="w", padding=(8, 7), space=8,
                background=p.surface, foreground=p.text)
    # The enclosing card supplies the one-pixel border around the table.
    s.layout("Treeview", [("Treeview.treearea", {"sticky": "nsew"})])
    s.configure("Treeview", rowheight=42, background=p.surface, foreground=p.text)
    s.configure("Categories.Treeview", rowheight=32, background=p.subtle, fieldbackground=p.subtle)
    s.configure("Treeview.Cell", padding=(TREE_TEXT_PAD, 0))
    s.configure("Categories.Treeview.Cell", padding=0)
    # Center app icons and checklist boxes in the leading column of these flat tables.
    s.layout("Treeview.Item", [("Treeitem.image", {"sticky": ""})])
    s.layout("Categories.Treeview.Item", [("Treeitem.padding", {"sticky": "nsew", "children": [
        ("Treeitem.image", {"sticky": ""})]})])
    s.configure("Categories.Treeview.Item", padding=(16, 0, 0, 0))
    s.layout("Compact.Categories.Treeview.Item", [("Treeitem.image", {"sticky": ""})])
    # Keep tagged error text visible on the selection background.
    s.map("Treeview", background=[("selected", "focus", "user1", selected_focus), ("selected", p.selection)],
          foreground=[])
    style_heading_dividers(s, p.line)
    style_sort_chevrons(s, p.muted)
    s.configure("Treeview.Heading", font=HEADING_FONT, background=p.canvas,
                foreground=p.muted, padding=(TREE_TEXT_PAD, 8), relief="flat", borderwidth=0,
                compound="right", space=0)
    s.map("Treeview.Heading", background=[("active", p.subtle)])
    s.configure("TScrollbar", background=p.subtle, troughcolor=p.surface, arrowcolor=p.muted,
                arrowsize=11, borderwidth=0, lightcolor=p.subtle, darkcolor=p.subtle)
    s.map("TScrollbar", background=[("active", p.line)])
    # Let the surrounding outline draw the outer edges of these scrollbars.
    scrollbar_layout = [("padding", {"sticky": "nsew", "children": s.layout("Vertical.TScrollbar")})]
    for name, padding in (("Combobox", (0, 0, -1, 0)), ("Release", (0, -1, -1, -1))):
        scrollbar_style = f"{name}.Vertical.TScrollbar"
        s.layout(scrollbar_style, scrollbar_layout)
        s.configure(scrollbar_style, padding=padding)
