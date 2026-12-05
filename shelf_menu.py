"""Shared popup menus for Relf commands and choices."""

import tkinter as tk
from tkinter import ttk

from shelf_focus import tab_focus
from shelf_icons import set_button_icon
from shelf_i18n import tr
from shelf_theme import bind_button_badge, work_area


class AppMenu(tk.Toplevel):
    item_pady = 0

    def __init__(self, owner):
        super().__init__(owner, borderwidth=0)
        self.withdraw()
        self.overrideredirect(True)
        self.transient(owner.winfo_toplevel())
        self.border = ttk.Frame(self, style="Line.TFrame", padding=1)
        self.border.pack(fill="both", expand=True)
        self.panel = ttk.Frame(self.border, style="Surface.TFrame", padding=4)
        self.panel.pack(fill="both", expand=True)
        self.buttons = {}
        self.opening_pointer = None
        self.previous_grab = None
        self.icon_names = {}
        self.images = {}
        self.bind("<ButtonPress>", self.outside_press)
        self.bind("<FocusOut>", self.focus_left)
        self.bind("<Escape>", self.dismiss)
        self.bind("<Tab>", lambda _: self.traverse(1))
        self.bind("<Shift-Tab>", lambda _: self.traverse(-1))
        self.bind("<<PrevWindow>>", lambda _: self.traverse(-1))
        self.bind("<Return>", self.invoke_focused)
        self.bind("<KP_Enter>", self.invoke_focused)
        self.bind("<Down>", lambda _: self.move_focus(1))
        self.bind("<Up>", lambda _: self.move_focus(-1))
        self.protocol("WM_DELETE_WINDOW", self.dismiss)

    def add_action(self, label, command, *, icon):
        def choose():
            self.dismiss()
            command()

        button = ttk.Button(self.panel, text=label, command=choose, style="AppMenu.TButton",
                            compound="left", takefocus=False)
        button.state(["disabled"])
        self.icon_names[button] = icon
        self.add_button(label, button)

    def refresh_icons(self, palette):
        for button, name in self.icon_names.items():
            self.refresh_icon(button, name, palette)

    def refresh_icon(self, button, name, palette):
        self.images[button] = set_button_icon(button, name, palette.text, palette.muted)

    def set_action_icon(self, button, name, palette):
        if self.icon_names[button] != name:
            self.icon_names[button] = name
            self.refresh_icon(button, name, palette)

    def refresh_labels(self):
        for label, button in self.buttons.items():
            button.configure(text=tr(label))

    def add_checkbutton(self, label, variable, command):
        button = ttk.Checkbutton(self.panel, text=label, variable=variable, command=command,
                                 style="AppMenu.TCheckbutton", takefocus=False)
        self.add_button(label, button)

    def add_button(self, label, button):
        button.pack(fill="x", pady=self.item_pady)
        for event in ("<Enter>", "<Motion>"):
            button.bind(event, lambda e: self.hover_choice(e, button))
        button.bind("<Leave>", self.hover_choice)
        self.buttons[label] = button

    def add_separator(self):
        ttk.Frame(self.panel, height=1, style="Line.TFrame").pack(fill="x", padx=10, pady=4)

    def hover_choice(self, event, button=None):
        # Mapping a popup can send pointer events before the mouse has moved.
        if (event.x_root, event.y_root) == self.opening_pointer or not self.winfo_viewable():
            return
        self.opening_pointer = None
        target = button if button is not None and button.instate(["!disabled"]) else self
        if self.focus_get() != target:
            target.focus_set()

    def move_focus(self, step):
        enabled = [button for button in self.buttons.values() if button.instate(["!disabled"])]
        if enabled:
            current = self.focus_get()
            index = enabled.index(current) + step if current in enabled else (0 if step > 0 else -1)
            enabled[index % len(enabled)].focus_set()
        return "break"

    def invoke_focused(self, event):
        if event.widget in self.buttons.values():
            event.widget.invoke()
        return "break"

    def traverse(self, step):
        self.dismiss()
        return tab_focus(self.master, step)

    def popup(self, screen_x, screen_y, *, keyboard=False):
        self.update_idletasks()
        width, height = self.winfo_reqwidth(), self.winfo_reqheight()
        left, top, right, bottom = work_area(self.master)
        x = max(left, min(screen_x, right - width))
        y = screen_y
        if y + height > bottom:
            y = max(top, screen_y - height)
        self.show_at(x, y, keyboard=keyboard)

    def show_at(self, x, y, *, keyboard=False):
        self.opening_pointer = self.master.winfo_pointerxy() if keyboard else None
        self.geometry(f"+{x}+{y}")
        self.deiconify()
        self.lift()
        self.update_idletasks()
        previous = self.grab_current()
        if previous is not self:
            self.previous_grab = previous
        self.grab_set()
        self.focus_force()
        self.focus_on_open(keyboard)

    def focus_on_open(self, keyboard):
        if keyboard:
            for button in self.buttons.values():
                if button.instate(["!disabled"]):
                    button.focus_set()
                    break

    def outside_press(self, event):
        x, y = event.x_root - self.winfo_rootx(), event.y_root - self.winfo_rooty()
        if not (0 <= x < self.winfo_width() and 0 <= y < self.winfo_height()):
            return self.dismiss()

    def focus_left(self, event):
        if event.widget is self:
            self.after_idle(self.dismiss_if_unfocused)

    def dismiss_if_unfocused(self):
        focused = self.focus_displayof()
        if self.winfo_viewable() and (focused is None or focused.winfo_toplevel() != self):
            self.dismiss(restore_focus=False)

    def dismiss(self, event=None, *, restore_focus=True):
        if self.winfo_viewable():
            if self.grab_current() is self:
                self.grab_release()
                if self.previous_grab is not None and self.previous_grab.winfo_exists():
                    self.previous_grab.grab_set()
            self.previous_grab = None
            self.withdraw()
            if restore_focus:
                self.restore_parent_focus()
        return "break"

    def restore_parent_focus(self):
        self.master.focus_set()


class DropdownMenu(AppMenu):
    item_pady = 1

    def __init__(self, owner):
        super().__init__(owner)
        self.join = ttk.Frame(self, style="Surface.TFrame", height=1)
        self.arrow = ttk.Label(owner, style="DropdownArrow.TLabel", takefocus=False)
        self.arrow.place(relx=1, rely=0.5, x="-9p", anchor="e")
        bind_button_badge(owner, self.arrow, self.sync_arrow)
        owner.configure(command=self.open_below)
        for key in ("<Down>", "<Return>", "<KP_Enter>", "<space>"):
            owner.bind(key, self.open_below)

    def sync_arrow(self):
        states = self.master.state()
        self.arrow.state([s if s in states else f"!{s}" for s in ("disabled", "selected", "pressed", "active", "focus")])

    def open_below(self, event=None):
        if self.winfo_viewable():
            return self.dismiss()
        if self.master.instate(["!disabled"]):
            self.update_idletasks()
            window = self.master.winfo_toplevel()
            if window.focus_lastfor() is self.master:
                window.focus_set()
            self.show_attached(work_area(self.master), keyboard=event is not None)
        return "break"

    def show_attached(self, bounds, *, keyboard=False):
        owner = self.master
        left, top, right, bottom = bounds
        width, height = self.winfo_reqwidth(), self.winfo_reqheight()
        owner_x, owner_y = owner.winfo_rootx(), owner.winfo_rooty()
        owner_right = owner_x + owner.winfo_width()
        owner_bottom = owner_y + owner.winfo_height()
        x = max(left, min(owner_right, right) - width)
        below = owner_bottom - 1 + height <= bottom
        y = owner_bottom - 1 if below else max(top, owner_y + 1 - height)
        # Keep the joining edge clear even when a menu is wider than its trigger.
        self.join.place(x=1, y=0 if below else height - 1, relwidth=1, width=-2, height=1)
        owner.state(["selected"])
        self.sync_arrow()
        self.show_at(x, y, keyboard=keyboard)

    def dismiss(self, event=None, *, restore_focus=True):
        self.master.state(["!selected"])
        self.sync_arrow()
        return super().dismiss(event, restore_focus=restore_focus)

    def restore_parent_focus(self):
        window = self.master.winfo_toplevel()
        window.focus_lastfor().focus_set()
