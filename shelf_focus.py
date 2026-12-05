"""Dialog modality and keyboard focus movement for Relf controls."""

import sys


def clear_button_focus(window):
    focused = window.tk.call("focus", "-lastfor", window)
    if window.tk.call("winfo", "class", focused) in ("Button", "TButton"):
        window.focus_set()


def make_modal(dialog):
    owner = dialog.master
    previous_grab = dialog.tk.call("grab", "current", dialog)
    dialog.grab_set()
    # A Tk grab alone cannot block the native title bar on Windows.
    disable_owner = sys.platform == "win32" and not owner.attributes("-disabled")
    if disable_owner:
        owner.attributes("-disabled", True)

    def restore_owner(event):
        if event.widget is not dialog:
            return
        if owner.winfo_exists():
            if disable_owner:
                owner.attributes("-disabled", False)
            clear_button_focus(owner)
        if previous_grab and dialog.tk.getboolean(dialog.tk.call("winfo", "exists", previous_grab)):
            dialog.tk.call("grab", "set", previous_grab)

    dialog.bind("<Destroy>", restore_owner, add="+")


def tab_focus(widget, step):
    command = "tk_focusNext" if step > 0 else "tk_focusPrev"
    widget.tk.call("tk::TabToWindow", widget.tk.call(command, widget))
    return "break"


def arrow_focus(event):
    widget = event.widget
    if str(widget.cget("takefocus")) == "0" or event.state & 0x2000D:
        return

    horizontal = event.keysym in ("Left", "Right")
    direction = 1 if event.keysym in ("Right", "Down") else -1

    def bounds(control):
        x, y = control.winfo_rootx(), control.winfo_rooty()
        width, height = control.winfo_width(), control.winfo_height()
        if horizontal:
            return x, width, y, height
        return y, height, x, width

    start, size, cross, span = bounds(widget)
    seen = {widget}
    candidate = widget.tk_focusNext()
    target, best = None, None
    while candidate not in seen:
        seen.add(candidate)
        near, length, edge, breadth = bounds(candidate)
        forward = direction * (near + length / 2 - start - size / 2)
        if forward > 0:
            aligned = cross < edge + breadth and edge < cross + span
            across = edge + breadth / 2 - cross - span / 2
            score = (not aligned, forward ** 2 + across ** 2)
            if best is None or score < best:
                target, best = candidate, score
        candidate = candidate.tk_focusNext()
    if target is not None:
        widget.tk.call("tk::TabToWindow", target)
    return "break"
