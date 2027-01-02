"""Standalone editor and offline preview for Arena profile schema 2."""

import json
import tkinter as tk
from pathlib import Path
from tkinter import ttk

if "ArenaSeries" not in globals():
    from arena_series import ArenaSeries, STUN_ITEMS, check_arena_profile, new_arena_profile


class ArenaPlanner:
    """Edit the same profile that the desktop client sends to the relay."""

    bg, card, field = "#0b0c11", "#14161e", "#222633"
    ink, dim, blue = "#edf0f9", "#adb6cd", "#5278e6"

    def __init__(self, win, catalog, dest):
        self.win, self.catalog, self.dest = win, catalog, Path(dest)
        win.title("Арена / Проверка серии")
        win.configure(bg=self.bg)
        self.unit = max(1, win.winfo_fpixels("1i") / 96)
        width = min(win.winfo_screenwidth() - 32, self.px(960))
        height = min(win.winfo_screenheight() - 90, self.px(680))
        win.geometry(f"{width}x{height}")
        win.minsize(min(width, self.px(790)), min(height, self.px(490)))
        self.options = {
            ("Предмет" if kind == "item" else "Приказ") + f"  {ident}    {name}":
            (kind, ident) for (kind, ident), name in catalog.items()
        }
        self.names = {value: name for name, value in self.options.items()}
        self.frames, self.rows = [], []
        self.note = tk.StringVar(win)
        self.vars = {}
        profile = new_arena_profile()
        if self.dest.exists():
            try:
                profile = check_arena_profile(
                    json.loads(self.dest.read_text(encoding="utf-8")), catalog)
            except (OSError, ValueError, json.JSONDecodeError):
                self.note.set("Ошибка чтения профиля. Открыты начальные значения.")
                self.dest = self.dest.with_suffix(".recovered.json")

        if isinstance(win, tk.Tk):
            ttk.Style(win).theme_use("clam")
            win.option_add("*TCombobox*Listbox.background", self.field)
            win.option_add("*TCombobox*Listbox.foreground", self.ink)
            win.option_add("*TCombobox*Listbox.selectBackground", self.blue)
            win.option_add("*TCombobox*Listbox.selectForeground", "white")

        head = self.frame(win, self.bg)
        self.label(head, "Арена / Серия действий", 14, self.ink, True).pack(side="left")
        self.label(head, "Локальная проверка без подключения к игре", 9, "#94afff").pack(
            side="right")

        footer = self.frame(win, self.bg, "bottom")
        self.btn(footer, "Сохранить профиль", self.save, True).pack(side="right")
        self.btn(footer, "Проверить", self.preview).pack(side="right", padx=8)
        tk.Label(footer, textvariable=self.note, bg=self.bg, fg="#adbfff",
                 font=("Segoe UI", 9), anchor="w").pack(fill="x", expand=True, pady=6)

        controls = self.frame(win)
        fields = (
            ("gap_ms", "Общее окно, мс", profile["gap_ms"]),
            ("step_retries", "Повторов шага", profile["step_retries"]),
            ("result_timeout_ms", "Тайм-аут ответа, мс", profile["result_timeout_ms"]),
        )
        for column, (key, caption, value) in enumerate(fields):
            self.vars[key] = tk.StringVar(win, str(value))
            self.label(controls, caption).grid(row=0, column=column, padx=7, sticky="w")
            self.number(controls, self.vars[key], 12).grid(
                row=1, column=column, padx=7, sticky="ew")
        for column, (key, caption) in enumerate((
                ("counter", "Ответный выстрел"),
                ("reserve", "Блокировка приказов")), start=len(fields)):
            self.vars[key] = tk.BooleanVar(win, profile[key])
            self.check(controls, self.vars[key], caption).grid(
                row=1, column=column, padx=10, sticky="w")

        bar = self.frame(win, self.bg)
        self.label(bar, "Последовательность", 11, self.ink, True).pack(side="left")
        self.btn(bar, "+ Добавить", self.add).pack(side="right")

        scenario = self.frame(win, self.card, "bottom")
        self.label(scenario, "Сценарий проверки", 10, self.ink, True).pack(side="left")
        self.distance = tk.StringVar(win, "110")
        self.moon_end = tk.StringVar(win, "0")
        self.shield_end = tk.StringVar(win, "0")
        for caption, variable in (("Дистанция", self.distance),
                                  ("Защита 1 до, мс", self.moon_end),
                                  ("Защита 6 до, мс", self.shield_end)):
            self.label(scenario, caption).pack(side="left", padx=(14, 4))
            self.number(scenario, variable, 7).pack(side="left")
        self.output = tk.Text(scenario, bg=self.card, fg="#aeead2", height=5, bd=0,
                              highlightthickness=0, font=("Consolas", 10), wrap="word")
        self.output.pack(fill="x", side="bottom", pady=(8, 0))

        box = tk.Frame(win, bg=self.card)
        box.pack(fill="both", expand=True, padx=16, pady=4)
        self.canvas = tk.Canvas(box, bg=self.card, highlightthickness=0, height=30)
        scroll = ttk.Scrollbar(box, command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.canvas.pack(fill="both", expand=True, side="left")
        self.table = tk.Frame(self.canvas, bg=self.card, padx=8, pady=6)
        anchor = self.canvas.create_window((0, 0), window=self.table, anchor="nw")
        self.canvas.bind("<Configure>",
                         lambda event: self.canvas.itemconfigure(anchor, width=event.width))
        self.table.bind("<Configure>",
                        lambda _event: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        win.bind("<MouseWheel>", self.wheel, add="+")

        for row in profile["steps"]:
            self.rows.append(self.row(row))
        for variable in (*self.vars.values(), self.distance, self.moon_end, self.shield_end):
            variable.trace_add("write", self.modified)
        self.render()
        if not self.note.get():
            self.preview()

    def px(self, value):
        return round(value * self.unit)

    def frame(self, parent, color=None, side="top"):
        frame = tk.Frame(parent, bg=color or self.card, padx=12, pady=5)
        self.frames.append(frame)
        frame.pack(fill="x", padx=16, pady=4, side=side)
        return frame

    def label(self, parent, text, size=9, color=None, bold=False):
        return tk.Label(parent, bg=parent["bg"], fg=color or self.dim, text=text,
                        font=("Segoe UI", size, "bold" if bold else "normal"))

    def btn(self, parent, text, command, primary=False):
        return tk.Button(parent, text=text, command=command, font=("Segoe UI", 9),
                         fg=self.ink, bg=self.blue if primary else self.field,
                         activebackground="#35456b", activeforeground="white",
                         borderwidth=0, padx=10, pady=4, cursor="hand2")

    def number(self, parent, variable, width=8):
        return tk.Entry(parent, textvariable=variable, bg=self.field, fg=self.ink,
                        bd=0, justify="center", insertbackground="white", width=width,
                        font=("Segoe UI", 10), highlightthickness=4,
                        highlightbackground=self.field)

    def check(self, parent, variable, text=""):
        return tk.Checkbutton(parent, variable=variable, text=text, bg=self.card,
                              activebackground=self.card, activeforeground=self.ink,
                              fg=self.ink, selectcolor=self.field, font=("Segoe UI", 9),
                              highlightthickness=0, cursor="hand2")

    def select(self, parent, variable, choices=None, width=16):
        style = ttk.Style(self.win)
        style.configure("Series.TCombobox", padding=4, arrowcolor=self.ink,
                        background=self.field, bordercolor=self.field,
                        lightcolor=self.field, darkcolor=self.field)
        style.map("Series.TCombobox", fieldbackground=[("readonly", self.field)],
                  foreground=[("readonly", self.ink)],
                  selectbackground=[("readonly", self.field)],
                  selectforeground=[("readonly", self.ink)])
        picker = ttk.Combobox(parent, state="readonly", style="Series.TCombobox",
                              textvariable=variable, values=tuple(choices or self.options),
                              width=width, height=16, font=("Segoe UI", 9))
        picker.bind("<MouseWheel>", lambda event: (self.wheel(event), "break")[1])
        return picker

    def wheel(self, event):
        if event.widget is not self.output and self.table.winfo_height() > self.canvas.winfo_height():
            self.canvas.yview_scroll(-int(event.delta / 120), "units")

    def modified(self, *_):
        self.output.configure(state="normal")
        self.output.delete("1.0", "end")
        self.output.configure(state="disabled")
        self.note.set("Параметры изменены. Нажмите «Проверить» для пересчета.")

    def row(self, source):
        action = tk.StringVar(self.win, self.names[(source["kind"], source["id"])])
        delay = tk.StringVar(self.win, str(source["delay_ms"]))
        guard = tk.BooleanVar(self.win, source["guard"])
        opening = tk.StringVar(
            self.win, "Ждать окно" if source["opening"] == "wait" else "Пропустить")
        radius = tk.StringVar(self.win, "" if source["radius"] is None else str(source["radius"]))
        outcome = tk.StringVar(self.win, "Попал")
        values = dict(action=action, delay=delay, guard=guard, opening=opening,
                      radius=radius, outcome=outcome)
        for variable in values.values():
            variable.trace_add("write", self.modified)
        values["alternatives"] = source.get("alternatives", [])
        return values

    def add(self):
        if len(self.rows) >= 20:
            self.note.set("В последовательности уже 20 действий")
            return
        self.rows.append(self.row({"kind":"item", "id":59,
                                   "delay_ms":int(self.vars["gap_ms"].get() or 801),
                                   "guard":True, "radius":None, "opening":"wait"}))
        self.modified()
        self.render()
        self.win.update_idletasks()
        self.canvas.yview_moveto(1)

    def move(self, index, delta):
        if delta == 0:
            if len(self.rows) == 1:
                self.note.set("В последовательности должно остаться хотя бы одно действие")
                return
            self.rows.pop(index)
        elif 0 <= index + delta < len(self.rows):
            self.rows[index], self.rows[index + delta] = self.rows[index + delta], self.rows[index]
        self.modified()
        self.render()

    def render(self):
        for child in self.table.winfo_children():
            child.destroy()
        self.table.columnconfigure(1, weight=1)
        titles = ("№", "Предмет или приказ", "Задержка, мс", "Ждать уязвимость",
                  "Первый шаг", "Радиус", "Результат", "Порядок")
        for column, title in enumerate(titles):
            self.label(self.table, title).grid(row=0, column=column, padx=4)
        for index, row in enumerate(self.rows):
            buttons = tk.Frame(self.table, bg=self.card)
            for caption, delta in (("↑", -1), ("↓", 1), ("×", 0)):
                self.btn(buttons, caption,
                         lambda i=index, d=delta: self.move(i, d)).pack(side="left", padx=1)
            opening = self.select(self.table, row["opening"], ("Пропустить", "Ждать окно"), 11)
            if index:
                opening.configure(state="disabled")
            widgets = (
                self.label(self.table, str(index + 1), 10, "#88a4ff", True),
                self.select(self.table, row["action"], width=22),
                self.number(self.table, row["delay"]),
                self.check(self.table, row["guard"]),
                opening,
                self.number(self.table, row["radius"], 6),
                self.select(self.table, row["outcome"],
                            ("Попал", "Промах", "Отказ", "Нет ответа"), 10),
                buttons,
            )
            if self.options[row["action"].get()] not in STUN_ITEMS:
                widgets[3].configure(state="disabled")
            widgets[1].bind("<<ComboboxSelected>>", lambda _e:self.render())
            for column, widget in enumerate(widgets):
                widget.grid(row=index + 1, column=column,
                            sticky="ew" if column == 1 else "", padx=4, pady=4)

    def profile(self):
        profile = {
            "schema": 2,
            "gap_ms": int(self.vars["gap_ms"].get()),
            "result_timeout_ms": int(self.vars["result_timeout_ms"].get()),
            "step_retries": int(self.vars["step_retries"].get()),
            "reserve": self.vars["reserve"].get(),
            "counter": self.vars["counter"].get(),
            "steps": [],
        }
        for index, row in enumerate(self.rows):
            kind, ident = self.options[row["action"].get()]
            radius_text = row["radius"].get().strip()
            profile["steps"].append({
                "kind": kind,
                "id": ident,
                "delay_ms": int(row["delay"].get()),
                "guard": row["guard"].get(),
                "radius": int(radius_text) if radius_text else None,
                **({"alternatives": row["alternatives"]} if row["alternatives"] else {}),
                "opening": ("wait" if row["opening"].get() == "Ждать окно" else "skip")
                           if index == 0 else "wait",
            })
        return check_arena_profile(profile, self.catalog)

    def save(self):
        try:
            profile = self.profile()
            temporary = self.dest.with_suffix(".tmp")
            temporary.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(self.dest)
            self.note.set("Сохранено локально: " + self.dest.name)
        except (ValueError, OSError) as error:
            self.note.set(str(error)[:80])

    def preview(self):
        try:
            profile = self.profile()
            distance = float(self.distance.get().replace(",", "."))
            effects = {1:int(self.moon_end.get()), 6:int(self.shield_end.get())}
            if not 0 <= distance <= 100000 or not all(0 <= value <= 3600000
                                                       for value in effects.values()):
                raise ValueError("Проверьте параметры сценария")
            lines = self.simulate(profile, distance, effects)
        except ValueError as error:
            self.note.set(str(error)[:80])
            return
        self.output.configure(state="normal")
        self.output.delete("1.0", "end")
        self.output.insert("end", "\n".join(lines))
        self.output.configure(state="disabled")
        self.output.yview_moveto(0)
        self.note.set("Расчет от первой атаки, мс")

    def simulate(self, profile, distance, effect_ends):
        impact = {key for key in self.catalog if key[0] == "item" and key[1] in (59, 82, 119)}
        runner = ArenaSeries(profile, self.catalog, impact)
        runner.begin(0, "opponent")
        now, cycles, lines = 0, 0, []
        while runner.target is not None and cycles < 300:
            cycles += 1
            effects = {key:value for key, value in effect_ends.items() if value > now}
            events = runner.advance(now, distance=distance, effects=effects, ammo="selected",
                                    ready_at=0, personal_ready_at=0, player=True)
            for event in events:
                if event["event"] == "counter":
                    lines.append(f"{now:>6}   Ответный выстрел")
                    runner.resolve_counter(now, event["serial"], event["target"], "hit")
                elif event["event"] == "cast":
                    outcome = self.rows[event["slot"]]["outcome"].get()
                    lines.append(f"{now:>6}   {self.catalog[event['action']]}: {outcome}")
                    if outcome != "Нет ответа":
                        result = {"Отказ":"refused", "Промах":"miss"}.get(outcome, "hit")
                        runner.resolve(now, event["serial"], event["target"], result)
                elif event["event"] == "skip":
                    lines.append(f"{now:>6}   Шаг пропущен: {event['reason']}")
                elif event["event"] == "timeout":
                    lines.append(f"{now:>6}   Тайм-аут ответа")
            if runner.target is None:
                break
            if runner.pending is None and events:
                continue
            due = runner.wake_at
            if due is None:
                future = [value for value in effect_ends.values() if value > now]
                if not future:
                    break
                due = min(future)
                lines.append(f"{now:>6}   Ожидание снятия защиты")
            if due <= now:
                due = now + 1
            now = due
        if cycles >= 300:
            lines.append("Проверка остановлена: превышено число шагов")
        return lines
